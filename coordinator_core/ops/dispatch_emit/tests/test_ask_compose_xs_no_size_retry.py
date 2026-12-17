"""The XS minimal script never reaches its pruned size-retry leg, and its remaining refusal names a remedy a caller can perform."""

from __future__ import annotations

import re

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_xs_minimal_script import _raw_xs_compose

_SIZE_RETRY_LABEL_RE = re.compile(r"label:\s*'size-retry'")
_SCOUTED_DECL_RE = re.compile(r"^\s*(?:const )?_scouted = .*$", re.MULTILINE)


def test_an_xs_scout_reply_without_an_exit_code_dispatches_no_size_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _raw_xs_compose(monkeypatch, xs_minimal=True)
    assert "_xsNoLeg('size-retry')" not in script
    assert not _SIZE_RETRY_LABEL_RE.search(script)
    decl = _SCOUTED_DECL_RE.search(script)
    assert decl is not None
    assert "_xsNoLeg" not in decl.group(0)
    assert decl.group(0).rstrip().endswith("_engineAsm ? _engineMerge(_engineAsm) : _scoutedFirst;")
    assert "else if (!_scoutAssembled) { _halted" in script


def test_the_non_xs_lane_keeps_its_size_retry_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _raw_xs_compose(monkeypatch, em_size="M")
    assert _SIZE_RETRY_LABEL_RE.search(script)
    assert "_xsNoLeg" not in script


def test_the_remaining_xs_refusal_names_an_engine_ask_arg_that_forces_the_full_route(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "off the XS lane" not in ask_compose.XS_NO_LEG_DECL_JS
    assert 'em_size "S"' in ask_compose.XS_NO_LEG_DECL_JS
    forced = _raw_xs_compose(monkeypatch, em_size="S", xs_minimal=True)
    assert "_xsNoLeg" not in forced
