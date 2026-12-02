"""A clean export whose overlay turns a module constant into a lazy module `__getattr__` does not read as a split import.

Observed 2026-12-02: the 0cb20e-3 + 62b168 joint land refused 'would split dirty imports: test_workflow_provenance.py
needs ask_compose.py: _INVOKE' while the overlaid ask_compose.py still served `_INVOKE` through `__getattr__`."""
import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

BEFORE = b"_X = 1\n"
IMPORTER = b"from pkg.mod import _X\n"


def _dest(tmp_path):
    dest = tmp_path / "dest"
    (dest / "pkg").mkdir(parents=True)
    (dest / "pkg" / "__init__.py").write_bytes(b"")
    (dest / "pkg" / "mod.py").write_bytes(BEFORE)
    (dest / "pkg" / "use.py").write_bytes(IMPORTER)
    return dest


def test_a_name_served_by_a_module_getattr_is_not_a_removed_import(tmp_path):
    lazy = b"def __getattr__(name):\n    if name == '_X':\n        return 1\n    raise AttributeError(name)\n"
    cov._reject_removed_imports(tmp_path, _dest(tmp_path), "HEAD", {"pkg/mod.py": lazy}, closure=["pkg/use.py"])


def test_a_name_truly_removed_still_refuses(tmp_path):
    with pytest.raises(cov.ExportError, match="split dirty imports"):
        cov._reject_removed_imports(tmp_path, _dest(tmp_path), "HEAD", {"pkg/mod.py": b"_Y = 2\n"}, closure=["pkg/use.py"])
