"""runtime_writes.parse refuses malformed entries; configured_roots and resolve admit only paths under a root."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import runtime_writes as rw

_DRIVE = "Q" + ":"


def test_parse_none_is_empty() -> None:
    assert rw.parse("C0", None) == ()


def test_parse_accepts_posix_drive_and_dir_entries() -> None:
    raw = ["/a/b.json", _DRIVE + "\\x\\y.json", _DRIVE + "/x/out/"]
    assert rw.parse("C0", raw) == tuple(raw)


@pytest.mark.parametrize(
    "entry",
    ["", "   ", "rel/x.json", "scratch_root:x", "/a/../b", _DRIVE + "\\a\\..\\b", 7, None],
)
def test_parse_refuses_malformed(entry: object) -> None:
    with pytest.raises(rw.RuntimeWriteError, match="C0"):
        rw.parse("C0", [entry])


def test_parse_refuses_non_list() -> None:
    with pytest.raises(rw.RuntimeWriteError, match="not a list"):
        rw.parse("C0", "/a/b")


def test_configured_roots_reads_scratch_through_get_and_stores_from_flat(tmp_path: Path) -> None:
    flat = {
        "stores.likeness_active.path": str(tmp_path / "likeness"),
        "stores.empty.path": "",
        "stores.likeness_active.other": "x",
        "paths.scratch_root": "ignored-by-flat",
    }
    roots = rw.configured_roots(get=lambda k: str(tmp_path / "scratch") if k == rw.SCRATCH_ROOT_KEY else None, flat=flat)
    assert roots == {
        "paths.scratch_root": tmp_path / "scratch",
        "stores.likeness_active.path": tmp_path / "likeness",
    }


def test_configured_roots_empty_when_nothing_set() -> None:
    assert rw.configured_roots(get=lambda k: None, flat={}) == {}


def test_resolve_admits_file_and_directory_grants(tmp_path: Path) -> None:
    scratch, store = tmp_path / "scratch", tmp_path / "store"
    scratch.mkdir()
    store.mkdir()
    roots = {rw.SCRATCH_ROOT_KEY: scratch, "stores.x.path": store}
    f = str(scratch / "run" / "m.json")
    d = str(store / "out") + "/"
    got = rw.resolve("C4B", [f, d], roots=roots)
    assert got == [(scratch / "run" / "m.json").resolve().as_posix(), (store / "out").resolve().as_posix() + "/"]


def test_resolve_admits_the_root_itself(tmp_path: Path) -> None:
    assert rw.resolve("C0", [str(tmp_path) + "/"], roots={"stores.x.path": tmp_path}) == [tmp_path.resolve().as_posix() + "/"]


def test_resolve_refuses_path_under_no_configured_root(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    outside = str(tmp_path / "elsewhere" / "x.json")
    with pytest.raises(rw.RuntimeWriteError) as exc:
        rw.resolve("C4B", [outside], roots={rw.SCRATCH_ROOT_KEY: scratch})
    msg = str(exc.value)
    assert "C4B" in msg and "elsewhere" in msg and rw.SCRATCH_ROOT_KEY in msg


def test_resolve_refuses_sibling_sharing_a_name_prefix(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    with pytest.raises(rw.RuntimeWriteError):
        rw.resolve("C0", [str(tmp_path / "scratch-evil" / "x")], roots={rw.SCRATCH_ROOT_KEY: scratch})


def test_resolve_with_no_root_configured_is_settings_key_missing(tmp_path: Path) -> None:
    with pytest.raises(rw.RuntimeWriteError, match="settings-key-missing: paths.scratch_root / stores"):
        rw.resolve("C0", [str(tmp_path / "x")], roots={})


def test_resolve_no_entries_needs_no_roots() -> None:
    assert rw.resolve("C0", [], roots={}) == []


def test_resolve_drive_letter_root_is_case_folded() -> None:
    root = Path(_DRIVE + "/Scratch")
    entry = _DRIVE.lower() + "/scratch/Run/out.json"
    if rw.os.name == "nt":
        assert rw.resolve("C0", [entry], roots={rw.SCRATCH_ROOT_KEY: root})
    else:
        got = rw.resolve("C0", [entry], roots={rw.SCRATCH_ROOT_KEY: root})
        assert got == [_DRIVE.lower() + "/scratch/Run/out.json"]


def test_resolve_refuses_when_configured_root_is_a_filesystem_root(tmp_path: Path) -> None:
    fs_root = Path(tmp_path.resolve().anchor)
    with pytest.raises(rw.RuntimeWriteError):
        rw.resolve("C0", [str(tmp_path / "x.json")], roots={rw.SCRATCH_ROOT_KEY: fs_root})
    narrow = tmp_path / "scratch"
    assert rw.resolve("C0", [str(narrow / "x.json")], roots={"a": fs_root, rw.SCRATCH_ROOT_KEY: narrow})


def test_resolve_drive_letter_other_root_is_refused() -> None:
    with pytest.raises(rw.RuntimeWriteError):
        rw.resolve("C0", [_DRIVE + "/other/x.json"], roots={rw.SCRATCH_ROOT_KEY: Path(_DRIVE + "/Scratch")})
