"""`land_run_run_count_scaling`: the exit rule, the replay plan and the added-run and added-agent seeding."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.benchmarks import land_run_run_count_scaling as scaling

#: `{"<record>|<case>": verdict digest}` of the base tree; the benchmark reads this literal.
BASE_DIGESTS: dict = {
    "warp-2026-12-22-0bade4-1-parked-run-empty-blockers-20261222T171942-fb23bb|base":
        "996169db894cfba95cfe6657317046a2db00c7a7781b71e2c695183a7caf2170",
    "warp-2026-12-22-0bade4-1-parked-run-empty-blockers-20261222T171942-fb23bb|overlap":
        "4e772f883ebe9e39ddca2e0a028974a9aef01161037cbdb981e8d218954d1e71",
    "warp-2026-12-22-0bade4-1-parked-run-empty-blockers-20261222T171942-fb23bb|later-commits":
        "ccf8c5f6a25820efe51b283140ecc93999d31214c9ac989b89d14d11ae2cd3ad",
    "ask-20261222T121840-10c24f|base": "7ed6bf653705a8f9e0aa516785b9a85648ea7096002b646bf25e3d05d931d92f",
    "ask-20261222T121840-10c24f|overlap": "a2db6e154a7c2968efb5ad745ba0d6bc559837dbedd5ebe803b6ecedc2682072",
    "ask-20261222T121840-10c24f|later-commits": "87dca382866bdc84fc1fb4d38a904d0af17a15a82cb2e22e1547716f70572a37",
}


def _row(idle: int = 0, agents: int = 0, **over: object) -> dict:
    row = {"record": "r", "case": "base", "idle_runs": idle, "session_agents": agents, "timeout": False,
           "elapsed_s": 5.0, "file_reads": 100, "git_spawns": 2, "process_time_ms": 1000.0, "verdict_digest": "d"}
    row.update(over)
    return row


def _zero() -> list:
    return [_row(), _row(process_time_ms=1100.0)]


def test_evaluate_passes_flat_counts_inside_the_spread() -> None:
    assert scaling.evaluate(_zero() + [_row(9500, process_time_ms=1190.0)], {"r|base": "d"}) == []


@pytest.mark.parametrize(
    "over, needle",
    [
        ({"file_reads": 101}, "file_reads"),
        ({"git_spawns": 3}, "git_spawns"),
        ({"process_time_ms": 1201.0}, "CPU"),
        ({"elapsed_s": 30.5}, "past"),
        ({"verdict_digest": "e"}, "digest"),
    ],
)
def test_evaluate_refuses_each_drift(over: dict, needle: str) -> None:
    failures = scaling.evaluate(_zero() + [_row(9500, **over)], {"r|base": "d"})
    assert any(needle in f for f in failures), failures


def test_evaluate_refuses_a_missing_pin_and_a_timeout() -> None:
    assert scaling.evaluate([_row()], {})
    failures = scaling.evaluate([_row(timeout=True, elapsed_s=90.0, verdict_digest=None)], {"r|base": "d"})
    assert len(failures) == 1 and "past" in failures[0]


def test_plan_repeats_the_zero_cell_and_runs_each_case_once_at_zero() -> None:
    planned = scaling.plan_replays(["r"], [0, 9], [0, 2], list(scaling.CASES), 3)
    assert planned.count(("r", "base", 0, 0)) == 3
    assert {p for p in planned if p[1] == "base"} == {("r", "base", i, a) for i in (0, 9) for a in (0, 2)}
    assert [p for p in planned if p[1] != "base"] == [("r", "overlap", 0, 0), ("r", "later-commits", 0, 0)]


def test_load_pins_reads_the_literal_in_this_file() -> None:
    assert scaling.load_pins(Path(__file__)) == BASE_DIGESTS


def test_normalise_masks_shas_times_and_seeded_ids() -> None:
    got = scaling.normalise({"b": {"y", "x"}, "a": "plan-1 at 2026-12-22T10:00:00Z deadbeef1"}, {"plan-1": "<p>"})
    assert got == {"a": "<p> at <time> <sha>", "b": ["x", "y"]}


def _repo(tmp_path: Path) -> Path:
    from coordinator_core.git.run import run_git

    assert run_git(["init", "-q"], cwd=str(tmp_path)).ok
    return tmp_path


def test_idle_runs_cover_every_kind_and_name_no_landing_path(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    made = scaling.add_idle_runs(root, len(scaling.IDLE_KINDS))
    assert [kind for _id, kind in made] == list(scaling.IDLE_KINDS)
    for run_id, _kind in made:
        assert (root / "state" / "warp" / run_id / "run.json").is_file()
        assert not scaling.claims_landing(root, run_id, ["src/landing.py"])


_FRESH_CHECK = """
import json, sys
from pathlib import Path
from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

root = Path(sys.argv[1])
parsed = []
real = idx._parse_file
idx._parse_file = lambda file: parsed.append(str(file)) or real(file)
idx.entries(root)
rows = {}
for run_id in json.loads(sys.argv[2]):
    row = idx.claim_get(root, run_id)
    rows[run_id] = None if row is None else [row["p"], row["x"], row["u"]]
print(json.dumps({"parsed": parsed, "rows": rows}))
"""


def test_idle_runs_declare_their_own_path_and_a_fresh_process_reads_rows_and_parses_nothing(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    made = scaling.add_idle_runs(root, 2 * len(scaling.IDLE_KINDS))
    own = {run_id: f"idle/r{i}/m.py" for i, (run_id, kind) in enumerate(made) if kind != "past-ttl"}
    for run_id, path in own.items():
        manifest = json.loads((root / "state" / "warp" / run_id / "manifest.json").read_text(encoding="utf-8"))
        assert [p for row in manifest["rows"] for p in row["writes"]] == [path]
    done = subprocess.run(
        [sys.executable, "-c", _FRESH_CHECK, str(root), json.dumps(list(own))],
        cwd=str(Path(scaling.__file__).resolve().parents[2]), capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 0, done.stderr
    got = json.loads(done.stdout)
    assert got["parsed"] == []
    assert got["rows"] == {run_id: [[path], [], 0] for run_id, path in own.items()}


def test_added_agents_each_have_an_owner_and_a_sink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import drift_attribution
    from coordinator_core.session import core

    root = _repo(tmp_path)
    session = "5e1f0000-0000-4000-8000-0000000000c0"
    monkeypatch.setenv("COORDINATOR_SESSION_ID", session)
    core.init(session, cwd=str(root))
    scaling.add_session_agents(root, session, 3)
    assert len(drift_attribution.session_agent_ids(root, session)) == 3
