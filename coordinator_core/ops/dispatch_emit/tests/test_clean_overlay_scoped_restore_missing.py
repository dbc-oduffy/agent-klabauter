"""A timed-out export step names itself and its command."""
from __future__ import annotations

import subprocess

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov


def test_a_timed_out_export_step_names_itself_as_export_unavailable_with_its_command():
    exc = subprocess.TimeoutExpired(["git", "ls-files", "-d", "-z"], 240.0)
    err = cov._timeout_error(exc, "advance")
    assert isinstance(err, cov.ExportError)
    assert err.export_unavailable["step"] == "advance"
    assert err.export_unavailable["command"] == "git ls-files -d -z"
    assert err.export_unavailable["timeout_s"] == 240.0
