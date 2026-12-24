"""Does slow reach-claims judging leave `dispatch.land_run` its later verify steps, and does a parked land
resume at its stop instead of re-judging.

Three rows, each measured over one `dispatch.land_run` of a product landing whose delivery note carries
reach claims and whose clean-overlay verdict reads `mismatch`, so the land reaches
`clean_overlay_verify.REVERIFY_STEP`. The scenarios live in `benchmarks/tests/test_land_reach_share_probe.py`
and run in a pytest child so the test fixtures and their isolation apply; the judge's
slowness is a substituted `land_deadline._now`, so nothing sleeps.

  slow_judge  `reverify_entered_left_secs` op budget left when the reverify step was entered (None when the
              land never reached it); `halt_spent_by` the leg a parked reply names as `spent_by` (None when
              the first send did not park); `reach_owed` the gate's `owed` list (None when the gate never ran)
  resume      `first_send_parked` the first send parked at the reverify step; `judge_runs_on_resend`
              `judge_reach_claims` calls made while the parked land was re-sent through the land-resume drain;
              `reached_parked_leg` the re-sent land entered the reverify step again
  ac2d2e_profile  the run-ac2d2e leg profile (2.0s spent before the judge, 1.4s inside it) on a reviewed
              green landing: `judge_cap_secs` the judge step's bound at entry (None when it never ran);
              `halted_at` the leg the land halted at (None when it committed); `committed` the land committed

One JSON object, `{"slow_judge": {...}, "resume": {...}, "ac2d2e_profile": {...}}`. Process time and counts only; wall clock is
never a figure. Exits 1 when a scenario wrote no row.

    python coordinator_core/benchmarks/land_reach_share_probe.py [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from coordinator_core.benchmarks import fixture_settings_home  # noqa: E402
from coordinator_core.testing import spawn_depth  # noqa: E402
from coordinator_core.testing.nested_session_guard import guarded_child_env  # noqa: E402
from coordinator_core.win_portability import no_console_creationflags  # noqa: E402

TEST_FILE = "coordinator_core/benchmarks/tests/test_land_reach_share_probe.py"
OUT_ENV = "LAND_REACH_SHARE_PROBE_OUT"
ROW_SELECTOR = "probe_row"
ROW_FIELDS = {
    "slow_judge": ("reverify_entered_left_secs", "halt_spent_by", "reach_owed"),
    "resume": ("first_send_parked", "judge_runs_on_resend", "reached_parked_leg"),
    "ac2d2e_profile": ("judge_cap_secs", "halted_at", "committed"),
}
TIMEOUT_SECS = 300


def check_rows(rows: dict) -> dict:
    """`rows` when it carries exactly the three rows with exactly their fields; `ValueError` otherwise."""
    if not isinstance(rows, dict) or set(rows) != set(ROW_FIELDS):
        raise ValueError(f"rows must be {sorted(ROW_FIELDS)}, got {sorted(rows) if isinstance(rows, dict) else rows!r}")
    for name, fields in ROW_FIELDS.items():
        row = rows[name]
        if not isinstance(row, dict) or not set(fields) <= set(row):
            raise ValueError(f"row {name} must carry {list(fields)}, got {row!r}")
    return rows


def run_probe(repo: Path = _REPO) -> dict:
    """The three measured rows; `RuntimeError` when the pytest child wrote none or an incomplete set."""
    with tempfile.TemporaryDirectory(prefix="land-reach-share-") as tmp, fixture_settings_home(tmp):
        out = Path(tmp) / "rows.json"
        selection = [TEST_FILE]
        refusal = spawn_depth.refusal_for_spawn(os.environ) or spawn_depth.selection_includes_spawner(
            selection, os.environ, str(repo)
        )
        if refusal:
            raise RuntimeError(refusal)
        env = {**guarded_child_env(os.environ, repo), OUT_ENV: str(out)}
        ran = subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", TEST_FILE, "-k", ROW_SELECTOR],
            cwd=str(repo), env=env, capture_output=True, text=True, timeout=TIMEOUT_SECS,
            **no_console_creationflags(),
        )
        if not out.is_file():
            raise RuntimeError(f"scenarios wrote no rows (rc={ran.returncode}):\n{ran.stdout[-2000:]}{ran.stderr[-1000:]}")
        try:
            return check_rows(json.loads(out.read_text(encoding="utf-8")))
        except ValueError as exc:
            raise RuntimeError(f"scenarios wrote an incomplete set (rc={ran.returncode}): {exc}\n{ran.stdout[-2000:]}") from exc


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="land_reach_share_probe")
    parser.add_argument("--json", action="store_true", help="print the rows as one JSON object")
    args = parser.parse_args(argv)
    try:
        rows = run_probe()
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"land_reach_share_probe: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(rows, indent=1, sort_keys=True))
    else:
        for name, fields in ROW_FIELDS.items():
            for field in fields:
                print(f"{name}.{field}={rows[name].get(field)}")
    return 0


if __name__ == "__main__":
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    raise SystemExit(main())
