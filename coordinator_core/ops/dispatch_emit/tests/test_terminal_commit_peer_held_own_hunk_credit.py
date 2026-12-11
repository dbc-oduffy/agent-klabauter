"""A run whose only product is HEAD plus its own hunk in a peer-held file is credited by the default
`dispatch.terminal_commit` entry: the credit gate never refuses `no-credited-chunk-landed`, and HEAD
carries the own hunk without the peer's. Without a recorded own blob the path stays withheld and the
peer's hunk never lands."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import credit_gate
from coordinator_core.ops.dispatch_emit.tests import test_terminal_commit_peer_session_hunk_scoped as fx

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def test_own_hunk_in_a_peer_held_file_is_credited_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, token = fx._build(tmp_path, monkeypatch, fx.NEW, baselined=True)

    out = fx._fire(root, fx.NEW, token)

    assert out.get("refused") != credit_gate.REFUSED_NO_CREDITED_LANDING, fx._reply(out)
    assert out.get("committed") is True, fx._reply(out)
    assert "X1" in (out.get("chunks_committed") or []), fx._reply(out)
    head = fx._head_blob(root)
    assert fx.OWN_MARK in head and fx.PEER_MARK not in head, fx._reply(out)
    assert fx.PEER_MARK in (root / fx.P).read_text(encoding="utf-8"), fx._reply(out)


def test_without_a_recorded_own_blob_the_peer_hunk_still_never_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, token = fx._build(tmp_path, monkeypatch, fx.NEW, baselined=False)
    seed = fx._head_blob(root)

    out = fx._fire(root, fx.NEW, token)

    assert fx._head_blob(root) == seed, fx._reply(out)
    assert fx.PEER_MARK in (root / fx.P).read_text(encoding="utf-8"), fx._reply(out)
