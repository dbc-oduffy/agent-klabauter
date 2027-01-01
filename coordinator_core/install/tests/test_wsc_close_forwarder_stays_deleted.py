"""
coordinator_core.install.tests.test_wsc_close_forwarder_stays_deleted

Purpose: `wsc-close.py` was renamed to `coordinator/bin/archive-session-scope.py`
and its temporary forwarder (`wsc-close.py` + `.cmd`) deleted once the
cross-repo caller (coordinator-content-repo's `sessionend-archive-session.py::_archive`)
was repointed -- see `docs/install/relocation-ledger.json`'s `wsc-close.py`
entry (`disposition: "moved"`, `forwarder: "none"`). `bin_inventory_gate.py`
catches an UN-RECORDED disappearance but has no opinion about the reverse
direction: a `wsc-close.py`/`.cmd` file silently reappearing in
`coordinator/bin/` without a ledger update reopens the exact reviewless-
warm-service risk the ledger entry's own reason field names ("an allowlist
row naming a path with nothing on it is reviewless warm-service the
instant a .py lands there again"). This is a pure filesystem check -- no
subprocess, no interpreter start -- so it stays well under this repo's
500ms brightline.

Negative-spec:
    - Does NOT re-implement `bin_inventory_gate`'s disappearance check;
      this only pins the resurrection direction that gate does not cover.
    - Does NOT assert anything about the ledger's prose -- only that the
      two concrete forwarder paths stay absent.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.engine_root import coordinator_engine_root_with_class


@pytest.mark.real_home  # live-tree oracle: resolves the real AGENT_KLABAUTER_ROOT via the
def test_wsc_close_forwarder_and_cmd_sibling_stay_deleted() -> None:
    # The CLASS-AWARE resolver, not the class-less sibling: every module under
    # `coordinator_core/install/` must resolve through it
    # (`test_install_uses_class_aware_root.py`), and this file was the one
    # offender. The class itself is not consulted -- the resolution-class gate's
    # value here is that on a checkout-less fleet box this reads the PUBLISHED
    # mirror's `coordinator/bin/`, which is the tree whose forwarder absence
    # actually matters there. The class-less form is gate-blind and would read
    # a live-tree path that box does not have. A box with no published engine
    # resolves to None; the checkout this test runs from is read either way.
    engine_root, _resolution_class = coordinator_engine_root_with_class()
    bin_dirs = {Path(__file__).resolve().parents[3] / "coordinator" / "bin"}
    if engine_root is not None:
        bin_dirs.add(Path(engine_root).resolve() / "coordinator" / "bin")
    assert all(d.is_dir() for d in bin_dirs), bin_dirs
    resurrected = [
        str(d / name) for d in bin_dirs for name in ("wsc-close.py", "wsc-close.cmd") if (d / name).exists()
    ]
    assert not resurrected, (
        "wsc-close.py/.cmd resurrected in coordinator/bin/ without a "
        "relocation-ledger update -- see docs/install/relocation-ledger.json's "
        f"wsc-close.py entry. Found: {resurrected}"
    )
