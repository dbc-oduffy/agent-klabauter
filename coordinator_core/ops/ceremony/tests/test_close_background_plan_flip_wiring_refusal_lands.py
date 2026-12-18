"""A plan whose rows all closed but whose declared wiring refuses ``implemented`` is stamped ``landed``."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import close_background as cb
from coordinator_core.ops.ceremony.tests.test_close_background_land_run_legs import (
    PLAN,
    _build,
    _fake_mint,
    _flip_ctx,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_WIRING = "wiring:\n  - id: suite\n    status: not_built\n"


def test_wiring_refusal_leaves_the_plan_landed_not_executing(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    sha = _build(root)
    _fake_mint(root / PLAN, root)
    path = root / PLAN
    path.write_text(
        path.read_text(encoding="utf-8").replace("status: approved\n", "status: executing\n" + _WIRING, 1),
        encoding="utf-8",
    )
    ctx = _flip_ctx(root, sha)
    result = cb._plan_flip(ctx)
    text = path.read_text(encoding="utf-8")
    assert "status: landed\n" in text and "status: implemented" not in text
    assert result.status == "failed" and "stamped landed, not implemented" in result.detail
    assert "wiring: suite" in result.detail
    assert ctx.written == [PLAN]
