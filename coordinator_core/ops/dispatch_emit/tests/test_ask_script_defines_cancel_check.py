"""A composed ask script that calls `_cancelCheck` defines it first (16f37ad63 shipped the calls without the definition:
every run halted at start with ReferenceError: _cancelCheck is not defined)."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.tests.test_row_prompt_rag_line import _ask_script


@pytest.mark.parametrize("served", [True, False])
def test_cancel_check_is_defined_before_its_first_call(tmp_path, monkeypatch, served):
    script = _ask_script(tmp_path, monkeypatch, served)
    if "_cancelCheck()" not in script:
        pytest.skip("this compose calls no cancel check")
    defined = script.find("async function _cancelCheck")
    assert defined != -1
    assert defined < script.find("_cancelCheck()")
    assert "let _cancelled" in script[:defined + 1] or "let _cancelled=" in script
