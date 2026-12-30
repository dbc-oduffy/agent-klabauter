"""A row the import-closure gate cannot grade says so in the publish output."""
import importlib.util
import sys
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location("publish_closure_skip", Path(__file__).resolve().parents[1] / "publish.py")
publish = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = publish  # a dataclass looks its module up here while the file loads
_SPEC.loader.exec_module(publish)


def _without_mode(tree_root):
    return 0, []


def _with_mode(tree_root, tests_only=False):
    return 0, []


def test_skip_is_named_only_for_a_tests_only_row_the_library_cannot_grade(monkeypatch):
    monkeypatch.setattr(publish, "find_import_closure_violations", _without_mode, raising=False)
    assert "SKIPPED for row-x" in publish._closure_skip_note("row-x", True)
    assert publish._closure_skip_note("row-x", False) is None
    monkeypatch.setattr(publish, "find_import_closure_violations", _with_mode)
    assert publish._closure_skip_note("row-x", True) is None
