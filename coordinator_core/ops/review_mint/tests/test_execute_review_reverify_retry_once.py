"""The re-verify worker call is wrapped in the composed script's `_relayRetryOnce`, and a bare phase runs it once."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from coordinator_core.ops.review_mint import execute_review as er
from coordinator_core.ops.review_mint.tests.test_execute_review_reverify_indeterminate import _phase


def test_helper_wraps_call_with_labelled_retry_and_single_run_fallback():
    js = er._reverify_retry_once("agent({x: 1})", "coordinator:code-reviewer")
    assert "typeof _relayRetryOnce === 'function'" in js
    assert "'review:coordinator:code-reviewer'" in js or '"review:coordinator:code-reviewer"' in js
    assert "() => agent({x: 1})" in js
    assert "(_l, _f) => _f()" in js


def test_phase_block_routes_the_worker_call_through_the_retry_wrapper():
    block = _phase()
    assert "_relayRetryOnce" in block
    assert "const worker = _hostReverify" in block


@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
@pytest.mark.parametrize("with_retry", [False, True])
def test_emitted_wrapper_runs_call_once_bare_and_delegates_when_defined(with_retry):
    js = er._reverify_retry_once("(calls.push(1), 'ok')", "a")
    prelude = "const calls = []; let delegated = 0;"
    if with_retry:
        prelude += " var _relayRetryOnce = (l, f) => { delegated++; return f(); };"
    script = f"{prelude} const r = {js}; console.log(JSON.stringify([r, calls.length, delegated]));"
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    assert out.strip() == f'["ok",1,{1 if with_retry else 0}]'
