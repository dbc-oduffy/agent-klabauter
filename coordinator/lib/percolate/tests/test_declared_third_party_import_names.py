from pathlib import Path

from percolate.doc_path_refs import declared_third_party


def test_pywin32_declares_its_win32_import_names(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "x"\ndependencies = ["PyYAML>=6", "pywin32>=306; sys_platform == \'win32\'"]\n',
        encoding="utf-8",
    )
    names = declared_third_party(pyproject)
    assert {"win32file", "win32api", "win32con", "win32pipe", "pywintypes", "yaml"} <= names
