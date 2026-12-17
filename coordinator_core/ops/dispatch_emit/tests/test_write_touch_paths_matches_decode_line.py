"""The batched touch-record scan names the same paths as folding every line through ``decode_line``."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_eviction as ev
from coordinator_core.ops.dispatch_emit import review_edits
from coordinator_core.session import touch_record

SINCE = 100.0


def _line(**over) -> bytes:
    rec = {"v": 1, "verb": "T", "ts": 150.0, "sid": "s1", "agent": None, "path": "a/b.py", "kind": "w"}
    rec.update(over)
    return (json.dumps({k: v for k, v in rec.items() if v is not ...}, separators=(",", ":")) + "\n").encode()


def _reference(raw: bytes) -> set:
    found = set()
    for line in touch_record.iter_complete_lines(raw):
        try:
            event = touch_record.decode_line(line)
        except touch_record.MalformedRecordLine:
            continue
        if event.verb == touch_record.VERB_TOUCH and event.kind != touch_record.KIND_READ and event.timestamp >= SINCE:
            rel = review_edits.norm(event.path)
            if not review_edits.out_of_worktree(rel) and not rel.startswith("scratch/"):
                found.add(rel)
    return found


GOOD = [
    _line(path="a/one.py"),
    _line(path="a/two.py", kind=None),
    _line(path="a\\win.py"),
    _line(path="./dot/x.py"),
    _line(path="a/hashed.py", hash="abc", name="n"),
]
REJECTED = [
    _line(path="a/read.py", kind="r"),
    _line(path="a/old.py", ts=5.0),
    _line(path="a/release.py", verb="R"),
    _line(path="scratch/x.py"),
    _line(path="/abs/x.py"),
    _line(path="C:/abs/x.py"),
    _line(path="../up/x.py"),
    _line(path="a/badkind.py", kind="z"),
    _line(path="a/badhash.py", hash=3),
    _line(path="a/badname.py", name=3),
    _line(path="a/badsid.py", sid=""),
    _line(path="a/badagent.py", agent=3),
    _line(path=""),
    _line(path=3),
    _line(path="a/nover.py", v=...),
    _line(path="a/nots.py", ts=...),
    _line(path="a/tsstr.py", ts="x"),
]


@pytest.mark.parametrize(
    "raw",
    [
        b"".join(GOOD),
        b"".join(REJECTED),
        b"".join(GOOD + REJECTED),
        b"".join(GOOD) + b'{"v":1,"verb":"T","ts":150,"sid":"s1","ag',
        b"".join(GOOD[:2]) + b"\n" + b"".join(GOOD[2:]),
        b"".join(GOOD[:2]) + b"not json\n" + b"".join(GOOD[2:]),
        b"".join(GOOD[:2]) + b"1,2\n" + b"".join(GOOD[2:]),
        b"".join(GOOD[:2]) + b"[1]\n" + b"".join(GOOD[2:]),
        b"".join(GOOD[:2]) + b"\xff\xfe\n" + b"".join(GOOD[2:]),
        b"",
    ],
)
def test_scan_names_the_paths_decode_line_names(raw: bytes) -> None:
    assert ev._write_touch_paths(raw, SINCE) == _reference(raw)


def test_the_good_and_rejected_corpus_are_not_vacuous() -> None:
    assert _reference(b"".join(GOOD)) == {"a/one.py", "a/two.py", "a/win.py", "dot/x.py", "a/hashed.py"}
    assert _reference(b"".join(REJECTED)) == set()
