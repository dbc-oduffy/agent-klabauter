"""Derived, per-owner index for the authoritative Codex usage JSONL."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3

if os.name == 'nt':
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _FileBasicInfo(ctypes.Structure):
        _fields_ = [('creation', ctypes.c_int64), ('access', ctypes.c_int64),
                    ('write', ctypes.c_int64), ('change', ctypes.c_int64),
                    ('attributes', wintypes.DWORD)]

    _get_file_info = ctypes.WinDLL('kernel32', use_last_error=True).GetFileInformationByHandleEx
    _get_file_info.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    _get_file_info.restype = wintypes.BOOL


_INLINE_REBUILD_BYTES = 32 * 1024
_SCHEMA = """
CREATE TABLE IF NOT EXISTS checkpoint (
    slot INTEGER PRIMARY KEY CHECK (slot = 1),
    fingerprint TEXT NOT NULL, pending BLOB
);
CREATE TABLE IF NOT EXISTS usage (
    child TEXT NOT NULL, request TEXT NOT NULL, first_offset INTEGER NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (child, request)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS usage_latest ON usage (child, first_offset DESC);
"""


class IndexNeedsPreparation(ValueError):
    """The historical ledger needs a rebuild before the bounded append path can use it."""


def _fingerprint(stream):
    info = os.fstat(stream.fileno())
    changed = info.st_ctime_ns
    if os.name == 'nt':
        # trap: Windows st_ctime is the creation time and survives in-place edits.
        basic = _FileBasicInfo()
        if not _get_file_info(msvcrt.get_osfhandle(stream.fileno()), 0, ctypes.byref(basic), ctypes.sizeof(basic)):
            raise ctypes.WinError(ctypes.get_last_error())
        changed = basic.change
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed]


def _request_key(value):
    if isinstance(value, bool) or (isinstance(value, float) and value.is_integer()):
        value = int(value)
    return json.dumps(value)


def _payloads(stream):
    offset = stream.tell()
    while True:
        line = stream.readline()
        if not line:
            return
        if not line.endswith(b'\n'):
            raise ValueError('usage ledger has an incomplete final line')
        event = json.loads(line)
        if isinstance(event, dict) and event.get('type') == 'coordinator_usage':
            payload = event.get('payload', {})
            if isinstance(payload.get('session_id'), str):
                yield (payload['session_id'], _request_key(payload.get('request_id')), offset, json.dumps(payload))
        offset += len(line)


class UsageIndex:
    def __init__(self, db, stream):
        self.db = db
        self.stream = stream

    def _index_from(self, offset):
        self.stream.seek(offset)
        self.db.executemany("""
            INSERT INTO usage VALUES (?, ?, ?, ?)
            ON CONFLICT (child, request) DO UPDATE SET payload = excluded.payload
            """, _payloads(self.stream))

    def _checkpoint(self, fingerprint, pending=None):
        self.db.execute('INSERT OR REPLACE INTO checkpoint VALUES (1, ?, ?)',
                        (json.dumps(fingerprint), pending))

    def reconcile(self, *, rebuild=False):
        current = _fingerprint(self.stream)
        row = self.db.execute('SELECT fingerprint, pending FROM checkpoint WHERE slot = 1').fetchone()
        if row is not None:
            previous, pending = json.loads(row[0]), row[1]
            if previous == current:
                if pending is not None:
                    with self.db:
                        self._checkpoint(current)
                return
            if pending is not None and self._recover_append(previous, current, pending):
                return
        if not rebuild and current[2] > _INLINE_REBUILD_BYTES:
            raise IndexNeedsPreparation('usage index needs preparation')
        with self.db:
            self.db.execute('DELETE FROM usage')
            self._index_from(0)
            if _fingerprint(self.stream) != current:
                raise ValueError('usage ledger changed during index rebuild')
            self._checkpoint(current)

    def _recover_append(self, previous, current, pending):
        written = current[2] - previous[2]
        if previous[:2] != current[:2] or not 0 < written <= len(pending):
            return False
        self.stream.seek(previous[2])
        if self.stream.read(written) != pending[:written] or pending[written - 1] != 10:
            return False
        os.fsync(self.stream.fileno())
        with self.db:
            self._index_from(previous[2])
            if _fingerprint(self.stream) != current:
                raise ValueError('usage ledger changed during recovery')
            self._checkpoint(current)
        return True

    def request(self, child, request):
        row = self.db.execute('SELECT payload FROM usage WHERE child = ? AND request = ?',
                              (child, _request_key(request))).fetchone()
        return json.loads(row[0]) if row else None

    def latest(self, child):
        row = self.db.execute('SELECT payload FROM usage WHERE child = ? ORDER BY first_offset DESC LIMIT 1',
                              (child,)).fetchone()
        return json.loads(row[0]) if row else None

    def append(self, events):
        data = b''.join((json.dumps(event, ensure_ascii=False) + '\n').encode('utf-8') for event in events)
        if not data:
            return
        before = _fingerprint(self.stream)
        row = self.db.execute('SELECT fingerprint FROM checkpoint WHERE slot = 1').fetchone()
        if json.loads(row[0]) != before:
            raise ValueError('usage ledger changed before append')
        # invariant: the intent precedes the source write; the offset only advances after fsync.
        with self.db:
            self._checkpoint(before, data)
        self.stream.write(data)
        self.stream.flush()
        os.fsync(self.stream.fileno())
        after = _fingerprint(self.stream)
        with self.db:
            self._index_from(before[2])
            if _fingerprint(self.stream) != after or after[2] != before[2] + len(data):
                raise ValueError('usage ledger changed during append')
            self._checkpoint(after)


@contextmanager
def open_usage_index(path: Path, *, rebuild=False):
    """Open and reconcile a ledger while the caller holds its existing kernel lock."""
    index_path = path.with_suffix('.usage-index.sqlite3')
    with path.open('a+b') as stream, closing(sqlite3.connect(index_path, timeout=0)) as db:
        db.executescript(_SCHEMA)
        index = UsageIndex(db, stream)
        index.reconcile(rebuild=rebuild)
        yield index
