"""`_land_coverage` types a commit landing zero own hunks of every measured code path `landed_no_code`, and
one landing none of some paths `partial`."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import land_run

PLAN = "docs/plans/2026-12/2026-12-10-x-e2ecfa.md"
ZERO = {"landed": 0, "left": 20, "left_hunks": ["1,1", "5,2"]}
FULL = {"landed": 3, "left": 0, "left_hunks": []}


def test_every_carried_path_landing_zero_hunks_is_landed_no_code() -> None:
    out = land_run._land_coverage(["src/a.py"], {"src/a.py"}, {}, PLAN, "r1", partial={"src/a.py": ZERO})
    assert out is not None
    assert out["land_outcome"] == "landed_no_code"
    assert out["ok"] is False
    assert "src/a.py" in out["withheld_code"]


def test_a_zero_landed_path_beside_a_fully_landed_one_is_partial() -> None:
    out = land_run._land_coverage(
        ["src/a.py", "src/b.py"], {"src/a.py", "src/b.py"}, {}, PLAN, "r1",
        partial={"src/a.py": ZERO, "src/b.py": FULL},
    )
    assert out is not None
    assert out["land_outcome"] == "partial"
    assert "ok" not in out
    assert set(out["withheld_code"]) == {"src/a.py"}
