"""Import closure of the published `scripts`, `bin` and `lib` mirror rows.

A row in `setup/publish-targets.portable` is an explicit allowlist, so a module
a published `.py` imports from its own directory ships only if it is named in
that same row. This test fails when a published top-level `.py` imports a
sibling module (or package) of its source directory that the row omits.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TARGETS_FILE = _REPO_ROOT / "setup" / "publish-targets.portable"

_FIELD_NAME = 0
_FIELD_SOURCE_REL = 3
_FIELD_ALLOWLIST = 6

_CHECKED_SOURCE_DIRS = ("scripts", "bin", "coordinator/bin", "coordinator/lib")


def _rows() -> "list[tuple[str, str, list[str]]]":
    """`(row_name, source_rel, positive_entries)` for each checked row with an allowlist."""
    rows = []
    for line in _TARGETS_FILE.read_text(encoding="utf8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        fields = line.split("|")
        if len(fields) <= _FIELD_ALLOWLIST:
            continue
        if fields[_FIELD_SOURCE_REL] not in _CHECKED_SOURCE_DIRS:
            continue
        entries = [
            e.strip()
            for e in fields[_FIELD_ALLOWLIST].split(",")
            if e.strip() and not e.strip().startswith("!")
        ]
        if entries:
            rows.append((fields[_FIELD_NAME], fields[_FIELD_SOURCE_REL], entries))
    return rows


def _imported_top_names(path: Path) -> "set[str]":
    """Top-level module names a file imports absolutely, at any nesting depth."""
    try:
        tree = ast.parse(path.read_text(encoding="utf8"))
    except (SyntaxError, UnicodeDecodeError):
        return set()
    names: "set[str]" = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
    return names


def _covered(entries: "list[str]", rel: str) -> bool:
    return any(rel == e or rel.startswith(e.rstrip("/") + "/") for e in entries)


def missing_sibling_imports(source_rel: str, entries: "list[str]") -> "list[str]":
    """`importer -> sibling` pairs where the sibling exists in source but is not allowlisted."""
    src = _REPO_ROOT / source_rel
    missing = []
    for entry in entries:
        if not entry.endswith(".py") or "/" in entry or not (src / entry).is_file():
            continue
        for name in sorted(_imported_top_names(src / entry)):
            for candidate in (f"{name}.py", name):
                path = src / candidate
                if candidate == entry or not (path.is_file() or (candidate == name and path.is_dir())):
                    continue
                if not _covered(entries, candidate):
                    missing.append(f"{entry} -> {candidate}")
                break
    return missing


@pytest.mark.parametrize(
    "row_name,source_rel,entries", _rows(), ids=[r[0] for r in _rows()]
)
def test_published_row_ships_every_sibling_module_it_imports(
    row_name: str, source_rel: str, entries: "list[str]"
) -> None:
    assert missing_sibling_imports(source_rel, entries) == [], (
        f"row {row_name!r} omits sibling modules its published files import"
    )


def test_scripts_row_ships_bind_roots() -> None:
    rows = {name: entries for name, _rel, entries in _rows()}
    assert "_bind_roots.py" in rows["agent-klabauter-scripts"]


def test_closure_check_flags_an_omitted_sibling(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "a.py").write_text("import _b\n", encoding="utf8")
    (tmp_path / "scripts" / "_b.py").write_text("", encoding="utf8")
    monkeypatch.setattr(sys.modules[__name__], "_REPO_ROOT", tmp_path)
    assert missing_sibling_imports("scripts", ["a.py"]) == ["a.py -> _b.py"]
    assert missing_sibling_imports("scripts", ["a.py", "_b.py"]) == []
