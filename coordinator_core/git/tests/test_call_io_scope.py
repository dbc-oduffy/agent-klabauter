"""Contract tests for call_io_scope: pinned by open counts, never by timers."""

from __future__ import annotations

import builtins
import os
import sys
import threading
import time

import pytest

from coordinator_core.git import call_io_scope as cis
from pathlib import Path


@pytest.fixture
def opens(monkeypatch: pytest.MonkeyPatch):
    real = builtins.open
    seen = []

    def counting(file, *a, **kw):
        seen.append(os.fspath(file))
        return real(file, *a, **kw)

    monkeypatch.setattr(builtins, "open", counting)
    return seen


def _count(opens, p) -> int:
    return sum(1 for x in opens if x == os.fspath(p))


def test_scope_reads_once(tmp_path: Path, opens) -> None:
    f = tmp_path / "a.txt"
    f.write_bytes(b"hi")
    with cis.call_io_scope():
        assert cis.scope_open()
        for _ in range(5):
            assert cis.read_bytes(f) == b"hi"
    assert _count(opens, f) == 1
    assert not cis.scope_open()


def test_invalidate_path_rereads(tmp_path: Path, opens) -> None:
    f = tmp_path / "a.txt"
    f.write_bytes(b"1")
    with cis.call_io_scope():
        cis.read_bytes(f)
        f.write_bytes(b"2")
        assert cis.read_bytes(f) == b"1"
        cis.invalidate(path=f)
        assert cis.read_bytes(f) == b"2"
    assert _count(opens, f) == 2


def test_invalidate_all(tmp_path: Path) -> None:
    f = tmp_path / "a.txt"
    f.write_bytes(b"1")
    with cis.call_io_scope():
        cis.read_bytes(f)
        cis.memo("ns", "k", lambda: 1)
        cis.invalidate()
        f.write_bytes(b"2")
        assert cis.read_bytes(f) == b"2"
        assert cis.memo("ns", "k", lambda: 9) == 9


def test_outside_scope_every_read_opens(tmp_path: Path, opens) -> None:
    f = tmp_path / "a.txt"
    f.write_bytes(b"x")
    for _ in range(3):
        assert cis.read_bytes(f) == b"x"
    assert _count(opens, f) == 3
    cis.invalidate(cis.HEAD_NAMESPACE)  # no-op outside a scope


def test_missing_cached_as_none(tmp_path: Path, opens) -> None:
    f = tmp_path / "missing"
    with cis.call_io_scope():
        assert cis.read_bytes(f) is None
        f.write_bytes(b"late")
        assert cis.read_bytes(f) is None
    assert _count(opens, f) == 1


def test_permission_error_not_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = tmp_path / "a.txt"
    f.write_bytes(b"x")
    real = builtins.open
    calls = {"n": 0}

    def flaky(file, *a, **kw):
        if os.fspath(file) == os.fspath(f):
            calls["n"] += 1
            if calls["n"] == 1:
                raise PermissionError("denied")
        return real(file, *a, **kw)

    monkeypatch.setattr(builtins, "open", flaky)
    with cis.call_io_scope():
        with pytest.raises(PermissionError):
            cis.read_bytes(f)
        assert cis.read_bytes(f) == b"x"
    assert calls["n"] == 2


def test_memo_once_per_key() -> None:
    n = {"c": 0}

    def compute() -> int:
        n["c"] += 1
        return n["c"]

    with cis.call_io_scope():
        assert cis.memo("ns", "k", compute) == 1
        assert cis.memo("ns", "k", compute) == 1
        assert cis.memo("ns", "other", compute) == 2
        assert cis.memo("ns2", "k", compute) == 3
    assert n["c"] == 3


def test_memo_outside_scope_always_computes() -> None:
    n = {"c": 0}

    def compute() -> int:
        n["c"] += 1
        return n["c"]

    assert cis.memo("ns", "k", compute) == 1
    assert cis.memo("ns", "k", compute) == 2


def test_memo_exception_not_cached() -> None:
    n = {"c": 0}

    def compute() -> str:
        n["c"] += 1
        if n["c"] == 1:
            raise ValueError("boom")
        return "ok"

    with cis.call_io_scope():
        with pytest.raises(ValueError):
            cis.memo("ns", "k", compute)
        assert cis.memo("ns", "k", compute) == "ok"
        assert cis.memo("ns", "k", compute) == "ok"
    assert n["c"] == 2


def test_invalidate_namespace_only_that_namespace() -> None:
    with cis.call_io_scope():
        cis.memo(cis.HEAD_NAMESPACE, "r", lambda: "old")
        cis.memo("other", "r", lambda: "keep")
        cis.invalidate(cis.HEAD_NAMESPACE)
        assert cis.memo(cis.HEAD_NAMESPACE, "r", lambda: "new") == "new"
        assert cis.memo("other", "r", lambda: "changed") == "keep"


def test_sibling_scopes_share_nothing(tmp_path: Path, opens) -> None:
    f = tmp_path / "a.txt"
    f.write_bytes(b"x")
    with cis.call_io_scope():
        cis.read_bytes(f)
        cis.memo("ns", "k", lambda: 1)
    with cis.call_io_scope():
        cis.read_bytes(f)
        assert cis.memo("ns", "k", lambda: 2) == 2
    assert _count(opens, f) == 2


def test_nested_scope_shadows(tmp_path: Path, opens) -> None:
    f = tmp_path / "a.txt"
    f.write_bytes(b"x")
    with cis.call_io_scope():
        cis.read_bytes(f)
        with cis.call_io_scope():
            cis.read_bytes(f)
        assert cis.scope_open()
        cis.read_bytes(f)
    assert _count(opens, f) == 2


def test_scope_closed_after_exception() -> None:
    with pytest.raises(RuntimeError):
        with cis.call_io_scope():
            raise RuntimeError("x")
    assert not cis.scope_open()


@pytest.mark.skipif(
    getattr(sys.flags, "thread_inherit_context", 0),
    reason="threads inherit the context under this flag",
)
def test_plain_thread_does_not_see_scope() -> None:
    seen = []
    with cis.call_io_scope():
        t = threading.Thread(target=lambda: seen.append(cis.scope_open()))
        t.start()
        t.join()
    assert seen == [False]


def test_module_imports_only_stdlib() -> None:
    import ast
    from pathlib import Path

    tree = ast.parse(Path(cis.__file__).read_text(encoding="utf-8"))
    mods = set()
    for node in tree.body:  # module level only: the bounded read imports `bounded_io` lazily
        if isinstance(node, ast.Import):
            mods.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            mods.add((node.module or "").split(".")[0])
    mods.discard("__future__")
    assert mods <= set(sys.stdlib_module_names)


def _stall_reads(monkeypatch: pytest.MonkeyPatch, release: threading.Event) -> None:
    from coordinator_core import bounded_io

    real = bounded_io._read_registered
    monkeypatch.setattr(bounded_io, "_read_registered", lambda p: (release.wait(10), real(p))[1])


def test_bounded_read_stall_raises_and_is_not_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.bounded_io import IoIndeterminate

    f = tmp_path / "halted.json"
    f.write_bytes(b"{}")
    release = threading.Event()
    _stall_reads(monkeypatch, release)
    try:
        with cis.call_io_scope():
            with pytest.raises(IoIndeterminate):
                cis.read_bytes(f, bounded=True)
            release.set()
            time.sleep(0.2)
            assert cis.read_bytes(f, bounded=True) == b"{}"
    finally:
        release.set()


def test_bounded_read_outside_scope_and_absent(tmp_path: Path) -> None:
    f = tmp_path / "x"
    f.write_bytes(b"ab")
    assert cis.read_bytes(f, bounded=True) == b"ab"
    assert cis.read_bytes(tmp_path / "missing", bounded=True) is None


def test_bounded_reads_scope_stall_raises_uncached_and_outside_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.bounded_io import IoIndeterminate

    f = tmp_path / "run.json"
    f.write_bytes(b"{}")
    release = threading.Event()
    _stall_reads(monkeypatch, release)
    try:
        with cis.call_io_scope():
            with cis.bounded_reads(deadline_secs=0.05):
                with pytest.raises(IoIndeterminate):
                    cis.read_bytes(f)
                release.set()
                time.sleep(0.2)
                assert cis.read_bytes(f) == b"{}"
                assert cis.read_bytes(tmp_path / "missing") is None
    finally:
        release.set()
    assert cis.read_bytes(f) == b"{}"


def test_bounded_reads_uses_bounded_io_only_inside(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import bounded_io

    calls = []
    real = bounded_io.read_bytes_bounded
    monkeypatch.setattr(
        bounded_io, "read_bytes_bounded", lambda p, deadline=0.25: (calls.append(deadline), real(p))[1]
    )
    f = tmp_path / "x"
    f.write_bytes(b"ab")
    assert cis.read_bytes(f) == b"ab"
    assert calls == []
    with cis.bounded_reads(0.07):
        assert cis.read_bytes(f) == b"ab"
        assert cis.bounded_path_read(f) == b"ab"
    assert calls == [0.07, 0.07]
    assert cis.read_bytes(f) == b"ab"
    assert len(calls) == 2


def test_bounded_path_read_stall_and_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.bounded_io import IoIndeterminate

    f = tmp_path / "x"
    f.write_bytes(b"ab")
    assert cis.bounded_path_read(tmp_path / "missing") is None
    release = threading.Event()
    _stall_reads(monkeypatch, release)
    try:
        with pytest.raises(IoIndeterminate):
            cis.bounded_path_read(f, deadline_secs=0.05)
    finally:
        release.set()


def test_unbounded_read_never_touches_bounded_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import bounded_io

    def boom(*a, **k):
        raise AssertionError("bounded path used")

    monkeypatch.setattr(bounded_io, "read_bytes_bounded", boom)
    f = tmp_path / "x"
    f.write_bytes(b"ab")
    assert cis.read_bytes(f) == b"ab"


def test_record_text_reads_once_only_in_a_records_scope(tmp_path: Path, opens) -> None:
    f, gone = tmp_path / "r.json", tmp_path / "gone.json"
    f.write_bytes(b"one")
    with cis.call_io_scope(records=True):
        for _ in range(3):
            assert cis.record_text(f) == "one"
            with pytest.raises(FileNotFoundError):
                cis.record_text(gone)
    assert (_count(opens, f), _count(opens, gone)) == (1, 1)


def test_record_text_sees_a_rewritten_record_in_a_plain_scope(tmp_path: Path) -> None:
    f = tmp_path / "r.json"
    f.write_bytes(b"one")
    with cis.call_io_scope():
        assert cis.record_text(f) == "one"
        f.write_bytes(b"two")
        assert cis.record_text(f) == "two"
