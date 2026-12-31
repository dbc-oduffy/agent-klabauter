"""Tests for coordinator_core.write_guards._memory_evict."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from coordinator_core.ops import queue_append
from coordinator_core.write_guards._memory_evict import evict_oldest


@pytest.fixture(autouse=True)
def _isolated_lessons(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Pin the lessons root so no test writes into the real repo's state/lessons."""
    root = tmp_path / "lessons-root"
    root.mkdir()
    monkeypatch.setenv("QUEUE_APPEND_OUTPUT_ROOT", str(root))
    monkeypatch.setattr(queue_append, "_lesson_temp_roots", lambda: [str(tmp_path)])
    return root


def _seed(mem, names_types) -> None:
    mem.mkdir()
    rows = []
    for i, (name, typ) in enumerate(names_types):
        p = mem / name
        fm = f"---\nname: {name}\ntype: {typ}\n---\nbody\n" if typ else "no frontmatter\n"
        p.write_text(fm, encoding="utf-8")
        os.utime(p, (1000 + i, 1000 + i))
        rows.append(f"- [{name}]({name}) - hook\n")
    (mem / "MEMORY.md").write_text("# idx\n" + "".join(rows), encoding="utf-8")


@pytest.mark.parametrize("typ", ["user", "feedback", "project", "reference"])
def test_evicts_oldest_row_and_logs(tmp_path: Path, typ) -> None:
    mem = tmp_path / "memory"
    _seed(mem, [("a.md", typ), ("b.md", "user"), ("c.md", "user")])
    rec = evict_oldest(mem)
    assert rec["name"] == "a.md" and rec["type"] == typ
    assert not (mem / "a.md").exists() and (mem / "b.md").exists()
    idx = (mem / "MEMORY.md").read_text(encoding="utf-8")
    assert "a.md" not in idx and "b.md" in idx and "# idx" in idx
    lines = (tmp_path / "memory-evictions.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    logged = json.loads(lines[0])
    assert set(logged) == {"path", "name", "type", "evicted_at", "lesson"}
    assert logged == rec
    assert logged["path"].endswith("a.md")


def test_evicted_body_lands_as_a_lesson_before_unlink(tmp_path: Path, _isolated_lessons) -> None:
    mem = tmp_path / "memory"
    _seed(mem, [("a.md", "feedback"), ("b.md", "user")])
    body = (mem / "a.md").read_bytes().decode("utf-8")
    rec = evict_oldest(mem)
    lesson = rec["lesson"]
    assert lesson.startswith(str(_isolated_lessons)) or lesson.startswith(
        str(_isolated_lessons.resolve())
    )
    text = open(lesson, encoding="utf-8").read()
    assert "evicted-from-memory" in text and "type: feedback" in text and "body" in text
    assert yaml.safe_load(text)["body"] == body


@pytest.mark.parametrize("body", [b"first\r\n  second  \r\n\r\n", b"  padded  \n", b"first\n \t\n", b"on"])
def test_lesson_preserves_exact_body_text(tmp_path: Path, body: bytes) -> None:
    mem = tmp_path / "memory"
    _seed(mem, [("a.md", None)])
    source = mem / "a.md"
    source.write_bytes(body)

    rec = evict_oldest(mem)

    assert yaml.safe_load(Path(rec["lesson"]).read_text(encoding="utf-8"))["body"] == body.decode("utf-8")
    assert not source.exists()


def test_failed_lesson_write_keeps_the_memory_and_logs_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.write_guards import _memory_evict

    mem = tmp_path / "memory"
    _seed(mem, [("a.md", "user"), ("b.md", "user")])

    def boom(*a, **k):
        raise OSError("no lessons root")

    monkeypatch.setattr(_memory_evict, "_write_lesson", boom)
    with pytest.raises(OSError):
        evict_oldest(mem)
    assert (mem / "a.md").exists()
    assert "a.md" in (mem / "MEMORY.md").read_text(encoding="utf-8")
    assert not (tmp_path / "memory-evictions.jsonl").exists()


@pytest.mark.parametrize("fault", ["different", "missing", "invalid-utf8", "malformed", "non-string", "changed", "vanished"])
def test_unverified_transfer_keeps_retirement_state(tmp_path: Path, monkeypatch, fault: str) -> None:
    from coordinator_core.write_guards import _memory_evict

    mem = tmp_path / "memory"
    _seed(mem, [("a.md", None), ("b.md", None)])
    source = mem / "a.md"
    original = b"first\r\n"
    source.write_bytes(original)
    os.utime(source, (1000, 1000))
    index = mem / "MEMORY.md"
    before = index.read_bytes()
    log = tmp_path / "memory-evictions.jsonl"
    log.write_bytes(b'{"name":"previous.md"}\n')
    lesson = tmp_path / "lesson.yaml"

    def write_fault(text, *_args):
        assert source.read_bytes() == original
        assert index.read_bytes() == before
        assert log.read_bytes() == b'{"name":"previous.md"}\n'
        if fault == "changed":
            source.write_bytes(b"first\n")
        elif fault == "vanished":
            source.unlink()
        invalid = {
            "different": b"body: different\n",
            "invalid-utf8": b"\xff",
            "malformed": b"body: [",
            "non-string": b"body: []\n",
        }
        if fault != "missing":
            lesson.write_bytes(invalid.get(fault, yaml.safe_dump({"body": text}).encode("utf-8")))
        return str(lesson)

    monkeypatch.setattr(_memory_evict, "_write_lesson", write_fault)
    with pytest.raises(OSError):
        evict_oldest(mem)
    if fault == "vanished":
        assert not source.exists()
    else:
        assert source.read_bytes() == (b"first\n" if fault == "changed" else original)
    assert (mem / "b.md").exists()
    assert index.read_bytes() == before
    assert log.read_bytes() == b'{"name":"previous.md"}\n'


def test_unknown_type_without_frontmatter(tmp_path: Path) -> None:
    mem = tmp_path / "memory"
    _seed(mem, [("a.md", None), ("b.md", "user")])
    assert evict_oldest(mem)["type"] == "unknown"


def test_empty_dir_returns_none_and_logs_nothing(tmp_path: Path) -> None:
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "MEMORY.md").write_text("# idx\n", encoding="utf-8")
    assert evict_oldest(mem) is None
    assert not (tmp_path / "memory-evictions.jsonl").exists()


def test_index_row_match_is_exact_link_target(tmp_path: Path) -> None:
    mem = tmp_path / "memory"
    _seed(mem, [("a.md", "user"), ("xa.md", "user")])
    evict_oldest(mem)
    idx = (mem / "MEMORY.md").read_text(encoding="utf-8")
    assert "(xa.md)" in idx and "(a.md)" not in idx


def test_log_appends(tmp_path: Path) -> None:
    mem = tmp_path / "memory"
    _seed(mem, [("a.md", "user"), ("b.md", "user")])
    evict_oldest(mem)
    evict_oldest(mem)
    assert len((tmp_path / "memory-evictions.jsonl").read_text().splitlines()) == 2


def test_failed_unlink_logs_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mem = tmp_path / "memory"
    _seed(mem, [("a.md", "user"), ("b.md", "user")])

    def boom(self, *a, **k):
        raise PermissionError("locked")

    monkeypatch.setattr(type(mem / "a.md"), "unlink", boom)
    with pytest.raises(OSError):
        evict_oldest(mem)
    assert not (tmp_path / "memory-evictions.jsonl").exists()
    assert (mem / "a.md").is_file()
    assert "a.md" in (mem / "MEMORY.md").read_text(encoding="utf-8")


def test_failed_row_drop_is_tolerated_after_unlink_and_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.write_guards import _memory_evict

    mem = tmp_path / "memory"
    _seed(mem, [("a.md", "user"), ("b.md", "user")])

    def boom(*a, **k):
        raise PermissionError("locked")

    monkeypatch.setattr(_memory_evict, "_drop_rows", boom)
    rec = evict_oldest(mem)
    assert rec["name"] == "a.md" and not (mem / "a.md").exists()
    assert len((tmp_path / "memory-evictions.jsonl").read_text().splitlines()) == 1


def test_failed_log_write_still_drops_index_rows_then_raises(tmp_path: Path) -> None:
    mem = tmp_path / "memory"
    _seed(mem, [("a.md", "user"), ("b.md", "user")])
    (tmp_path / "memory-evictions.jsonl").mkdir()
    with pytest.raises(OSError):
        evict_oldest(mem)
    assert not (mem / "a.md").exists()
    assert "a.md" not in (mem / "MEMORY.md").read_text(encoding="utf-8")


def test_oserror_propagates(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        evict_oldest(tmp_path / "missing")


@pytest.mark.parametrize(
    "race", ["replace-before", "replace-after", "change-lesson", "dual-save", "dual-save-windows"]
)
def test_the_file_retired_is_the_file_checked(tmp_path, monkeypatch, race):
    from coordinator_core.write_guards import _memory_evict

    dual_save = race.startswith("dual-save")
    mem = tmp_path / "memory"
    _seed(mem, [("a.md", "user")])
    path = mem / "a.md"
    index = mem / "MEMORY.md"
    rows = index.read_bytes()
    original = path.read_bytes()
    rename = Path.rename
    unlink = Path.unlink

    def racing_rename(self, dest):
        if race == "dual-save-windows" and dest == path:
            raise FileExistsError(path)
        if self == path and (race == "replace-before" or dual_save):
            path.write_bytes(b"first concurrent save")
        result = rename(self, dest)
        if self == path and dual_save:
            path.write_bytes(b"second concurrent save")
            assert result.read_bytes() == b"first concurrent save"
            assert path.read_bytes() == b"second concurrent save"
        if self == path and race == "change-lesson":
            lesson = next((tmp_path / "lessons-root").rglob("*.yaml"))
            lesson.write_bytes(b"body: changed\n")
        return result

    def racing_unlink(self, *args, **kwargs):
        if self.name == path.name and race == "replace-after":
            path.write_bytes(b"first concurrent save")
        return unlink(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", racing_rename)
        patch.setattr(Path, "unlink", racing_unlink)
        if race == "dual-save-windows":
            patch.setattr(_memory_evict, "os", SimpleNamespace(name="nt"))
        with pytest.raises(OSError) as caught:
            evict_oldest(mem)

    if dual_save:
        held, = mem.glob(".evict-*/a.md")
        assert path.read_bytes() == b"second concurrent save"
        assert held.read_bytes() == b"first concurrent save"
        assert isinstance(caught.value, _memory_evict.TwoSavesPreserved)
        assert caught.value.original == path
        assert caught.value.held == held
    elif race == "change-lesson":
        assert path.read_bytes() == original
    else:
        assert path.read_bytes() == b"first concurrent save"
    assert index.read_bytes() == rows
    assert not (tmp_path / "memory-evictions.jsonl").exists()


def test_equal_mtimes_choose_a_stable_name_after_invalid_utf8(tmp_path):
    mem = tmp_path / "memory"
    _seed(mem, [("b.md", "user"), ("a.md", "project"), ("0.md", None)])
    (mem / "0.md").write_bytes(b"\xff")
    for path in mem.iterdir():
        os.utime(path, (1000, 1000))
    assert evict_oldest(mem)["name"] == "a.md"
    assert (mem / "0.md").read_bytes() == b"\xff"
    assert (mem / "b.md").exists()
