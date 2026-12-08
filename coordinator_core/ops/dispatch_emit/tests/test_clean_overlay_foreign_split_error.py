"""ForeignSplitError carries importer, target and missing names and stays an ExportError with the unchanged message."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov


def test_foreign_split_error_is_an_export_error_with_the_unchanged_message():
    exc = cov.ForeignSplitError("pkg/test_a.py", "pkg/mod.py", ["b", "a"])
    assert isinstance(exc, cov.ExportError)
    assert (exc.importer, exc.target, exc.missing) == ("pkg/test_a.py", "pkg/mod.py", ["b", "a"])
    assert str(exc) == "clean export would split dirty imports: pkg/test_a.py needs pkg/mod.py: b, a"
