"""Scenarios and row shape of `coordinator_core/benchmarks/land_reach_share_probe.py`.

The `*_probe_row` tests drive the default `land_run._handler` over a mismatch-keyed overlay verdict with a
reach claim in the delivery note and write their measured row to the file named by the probe's out env var;
the probe runs them in a pytest child. Only invariants that hold before and after the reach-share fix are
asserted: the rows' figures are the probe's output, not these tests' contract."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path

import pytest

from coordinator_core.benchmarks import land_reach_share_probe as probe
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import land_deadline, land_resume, reach_claims, reach_claims_tree
from coordinator_core.ops.dispatch_emit import measured_rev as mr
from coordinator_core.ops.dispatch_emit.ask_contract import DELIVERY_NOTE_DIR
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_resume_e2e import RUN2, halted  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_reverify_budget_left import _arm, _drain_resend
from coordinator_core.ops.dispatch_emit.tests.test_land_run_foreign_dirt_in_reach_e2e import (
    FIXTURE,
    LANDING,
    _VERDICT,
    _track_fixture,
)
from coordinator_core.ops.dispatch_emit.tests.test_land_run_met_over_footprint_breach_incident import LANE
from coordinator_core.ops.dispatch_emit.tests.test_ledger_remaining_leg_footprint_fence import _terminal_with
from coordinator_core.ops.dispatch_emit.tests.test_reverify_measures_landing_tree_e2e import _stage

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

#: Seconds of fake clock one scanned file or import read inside the judge costs.
EVENT_SECS = 0.25
#: The run-ac2d2e receipt: legs before the judge, and the judge's own wall time.
AC2D2E_PRE_JUDGE_SECS = 2.0
AC2D2E_JUDGE_SECS = 1.4
FAN_ROOTS = ("m1", "m2", "m3")
FAN_LEAVES = ("l1", "l2", "l3")
_NOTE = "`lane_entry` reaches `far_target_a`\n\n`lane_entry` reaches `far_target_b`\n"
_LANE_SRC = "from .fan import m1, m2, m3\n\n\ndef lane_entry():\n    return m1, m2, m3\n"


def _emit(name: str, row: dict) -> None:
    """Merge `row` under `name` into the probe's out file; a no-op outside a probe run."""
    out = os.environ.get(probe.OUT_ENV)
    if not out:
        return
    path = Path(out)
    rows = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    rows[name] = row
    path.write_text(json.dumps(rows), encoding="utf-8")


def _temp_entries() -> set:
    """Every file and non-empty-dir path under the session temp dir; the empty `coordinator/` skeleton the session prunes is not one."""
    root = Path(tempfile.gettempdir())
    found = set()
    for dirpath, dirs, files in os.walk(root):
        found.update(str(Path(dirpath, f).relative_to(root)) for f in files)
        if not dirs and not files and Path(dirpath) != root and Path(dirpath).relative_to(root).parts[0] != "coordinator":
            found.add(str(Path(dirpath).relative_to(root)))
    return found


def _track_judge_fixture(root: Path) -> None:
    """A tracked import fan-out the claims' source reaches, with an unresolved import so the walk ends undecidable."""
    for mod in FAN_ROOTS:
        _write(root, f"x/fan/{mod}.py", "from . import " + ", ".join(FAN_LEAVES) + "\n")
    for leaf in FAN_LEAVES:
        _write(root, f"x/fan/{leaf}.py", "from .ghost import nothing\n")
    _write(root, "x/fan/__init__.py", "")
    _write(root, "x/far.py", "def far_target_a():\n    return 1\n\n\ndef far_target_b():\n    return 2\n")
    _git(root, "add", "x/fan", "x/far.py")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "judge fixture")


class _Land:
    """One mismatch-keyed product landing carrying reach claims, with the judge's slowness switchable."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.root, self.monkeypatch = root, monkeypatch
        self.probe = _arm(root, monkeypatch, tmp_path)
        self.offset = 0.0
        self.judge_calls = 0
        self.gate_summaries: list = []
        self.entered_left: list = []
        self.judge_caps: list = []
        self.tmp_path = tmp_path

    def slow_judge(self) -> None:
        """Every file read and import read inside the judge, once the judge's step is open, costs `EVENT_SECS`
        of fake clock; `land_deadline._now` is the only clock moved, so nothing sleeps."""
        real_now = land_deadline._now
        self.monkeypatch.setattr(land_deadline, "_now", lambda: real_now() + self.offset)

        def tick(real):
            def wrapped(tree, *args, **kwargs):
                if any(e["leg"] == reach_claims_tree.GREP_STEP for e in land_deadline.leg_costs()):
                    self.offset += EVENT_SECS
                return real(tree, *args, **kwargs)

            return wrapped

        for name in ("bytes", "imports"):
            self.monkeypatch.setattr(reach_claims_tree._Tree, name, tick(getattr(reach_claims_tree._Tree, name)))

    def ac2d2e_clock(self) -> None:
        """The run-ac2d2e receipt on the fake clock: `AC2D2E_PRE_JUDGE_SECS` pass before the judge is entered and
        `AC2D2E_JUDGE_SECS` pass inside its step, at its first file or import read; the judge step's bound at
        entry is the seconds its step yields, 0.0 when the step refuses at entry."""
        real_now = land_deadline._now
        self.monkeypatch.setattr(land_deadline, "_now", lambda: real_now() + self.offset)
        spent = {"inside": False}

        def tick(real):
            def wrapped(tree, *args, **kwargs):
                if not spent["inside"] and any(e["leg"] == reach_claims_tree.GREP_STEP for e in land_deadline.leg_costs()):
                    spent["inside"] = True
                    self.offset += AC2D2E_JUDGE_SECS
                return real(tree, *args, **kwargs)

            return wrapped

        for name in ("bytes", "imports"):
            self.monkeypatch.setattr(reach_claims_tree._Tree, name, tick(getattr(reach_claims_tree._Tree, name)))
        real_step = land_deadline.step

        @contextlib.contextmanager
        def step(name, cap_secs=None):
            try:
                with real_step(name, cap_secs) as secs:
                    if name == reach_claims_tree.GREP_STEP:
                        self.judge_caps.append(secs)
                    yield secs
            except land_deadline.LandDeadlineExceeded:
                if name == reach_claims_tree.GREP_STEP and not self.judge_caps:
                    self.judge_caps.append(0.0)
                raise

        self.monkeypatch.setattr(land_deadline, "step", step)
        real_judge = reach_claims_tree.judge_reach_claims

        def judge(*args, **kwargs):
            self.offset += AC2D2E_PRE_JUDGE_SECS
            return real_judge(*args, **kwargs)

        self.monkeypatch.setattr(reach_claims_tree, "judge_reach_claims", judge)

    def spy(self) -> None:
        real_judge, real_gate, real_reverify = reach_claims_tree.judge_reach_claims, reach_claims.reach_gate, cov.reverify_on_mismatch

        def judge(*args, **kwargs):
            self.judge_calls += 1
            return real_judge(*args, **kwargs)

        def gate(*args, **kwargs):
            refusal, summary = real_gate(*args, **kwargs)
            self.gate_summaries.append(summary)
            return refusal, summary

        def reverify(*args, **kwargs):
            deadline = land_deadline._DEADLINE.get()
            self.entered_left.append(None if deadline is None else max(0.0, deadline - land_deadline._now()))
            return real_reverify(*args, **kwargs)

        self.monkeypatch.setattr(reach_claims_tree, "judge_reach_claims", judge)
        self.monkeypatch.setattr(reach_claims, "reach_gate", gate)
        self.monkeypatch.setattr(cov, "reverify_on_mismatch", reverify)

    def stage(self, green: bool = False) -> tuple:
        root = self.root
        _track_fixture(root)
        _track_judge_fixture(root)
        resume, token = _stage(root)
        _write(root, LANE, _LANE_SRC)
        _write(root, f"{DELIVERY_NOTE_DIR}/{RUN2}.md", _NOTE)
        measured = mr.measured_rev(RUN2, LANDING, repo_root=root)
        if green:
            cov.write_verdict(root, RUN2, measured, cov.OverlayVerdict("green", "fresh", ("t/x.py",), argv=("pytest", "t/x.py")))
            assert cov.check_verdict(root, RUN2, measured).verdict == "green"
        else:
            cov.write_verdict(
                root, RUN2, {**measured, "blobs": {"x": "0" * 40}}, cov.OverlayVerdict("green", "stale", ("t/x.py",))
            )
            assert cov.check_verdict(root, RUN2, measured).verdict == "mismatch"
        _write(root, FIXTURE, '{"a": 9, "dirty": true}\n')
        return resume, token

    def first_send(self, green: bool = False) -> dict:
        resume, token = self.stage(green)
        self.spy()
        return _terminal_with(self.root, token, resume, _VERDICT)


def slow_judge_row(root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict:
    land = _Land(root, monkeypatch, tmp_path)
    land.slow_judge()
    first = land.first_send()
    owed = land.gate_summaries[-1].get(reach_claims.REACH_OWED, []) if land.gate_summaries else None
    return {
        "reverify_entered_left_secs": None if not land.entered_left else round(land.entered_left[0], 3),
        "halt_spent_by": first.get("spent_by") if first.get("parked") else None,
        "reach_owed": owed,
        "outcome": "landed" if first.get("committed") is True else "parked" if first.get("parked") else "refused",
        "refused": first.get("refused"),
    }


def ac2d2e_profile_row(root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict:
    land = _Land(root, monkeypatch, tmp_path)
    land.ac2d2e_clock()
    first = land.first_send(green=True)
    committed = first.get("committed") is True
    return {
        "judge_cap_secs": None if not land.judge_caps or land.judge_caps[0] is None else round(land.judge_caps[0], 3),
        "halted_at": None if committed else first.get("leg") or first.get("spent_by") or first.get("refused") or "unknown",
        "committed": committed,
        "reply": {k: first.get(k) for k in ("refused", "leg", "bound_by", "spent_by", "parked", "status", "error") if first.get(k)},
    }


def resume_row(root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict:
    land = _Land(root, monkeypatch, tmp_path)
    first = land.first_send()
    judged_first, reverified_first = land.judge_calls, len(land.entered_left)
    reply, done, _early = _drain_resend(root, monkeypatch, tmp_path)
    return {
        "first_send_parked": bool(first.get("parked")),
        "judge_runs_on_first_send": judged_first,
        "judge_runs_on_resend": land.judge_calls - judged_first,
        "reached_parked_leg": len(land.entered_left) > reverified_first or (reply or {}).get("committed") is True,
        "resend_outcome": None if reply is None else "landed" if reply.get("committed") is True else "refused",
        "resend_refused": None if reply is None else reply.get("refused"),
        "queue_done": (done or {}).get("outcome"),
    }


def test_slow_judge_probe_row(halted, monkeypatch, tmp_path) -> None:  # noqa: F811
    row = slow_judge_row(halted, monkeypatch, tmp_path)
    _emit("slow_judge", row)

    assert row["reverify_entered_left_secs"] is not None, row
    assert row["reach_owed"] is not None, row
    assert row["halt_spent_by"] not in {"reach_claims_tree.judge_reach_claims", "land_run.receipts"}, row
    assert set(probe.ROW_FIELDS["slow_judge"]) <= set(row), row


def test_ac2d2e_profile_probe_row(halted, monkeypatch, tmp_path) -> None:  # noqa: F811
    row = ac2d2e_profile_row(halted, monkeypatch, tmp_path)
    _emit("ac2d2e_profile", row)

    assert set(probe.ROW_FIELDS["ac2d2e_profile"]) <= set(row), row
    assert row["judge_cap_secs"] is not None and row["judge_cap_secs"] >= 1.0, row
    assert row["committed"] is True and row["halted_at"] is None, row
    assert row["reply"].get("spent_by") not in {"reach_claims_tree.judge_reach_claims", "land_run.receipts"}, row


def test_resume_probe_row(halted, monkeypatch, tmp_path) -> None:  # noqa: F811
    temp_before = _temp_entries()
    row = resume_row(halted, monkeypatch, tmp_path)
    _emit("resume", row)

    leaked = _temp_entries() - temp_before
    assert not leaked, f"the resume scenario left entries in the managed temp dir: {sorted(leaked)[:3]}"
    assert row["judge_runs_on_first_send"] >= 1, row
    if not row["first_send_parked"]:
        assert row["judge_runs_on_resend"] == 0, row
        assert row["reached_parked_leg"] is False, row
    assert set(probe.ROW_FIELDS["resume"]) <= set(row), row


def _rows() -> dict:
    return {
        "slow_judge": {"reverify_entered_left_secs": 0.0, "halt_spent_by": "x", "reach_owed": []},
        "resume": {"first_send_parked": True, "judge_runs_on_resend": 1, "reached_parked_leg": True},
        "ac2d2e_profile": {"judge_cap_secs": 1.0, "halted_at": None, "committed": True},
    }


def test_check_rows_accepts_the_three_rows_with_their_fields() -> None:
    assert probe.check_rows(_rows()) == _rows()


@pytest.mark.parametrize("drop", ["slow_judge", "resume", "ac2d2e_profile"])
def test_check_rows_refuses_a_missing_row(drop) -> None:
    rows = _rows()
    del rows[drop]
    with pytest.raises(ValueError):
        probe.check_rows(rows)


@pytest.mark.parametrize(
    "row,field",
    [("slow_judge", "reach_owed"), ("resume", "judge_runs_on_resend"), ("ac2d2e_profile", "judge_cap_secs")],
)
def test_check_rows_refuses_a_row_missing_a_field(row, field) -> None:
    rows = _rows()
    del rows[row][field]
    with pytest.raises(ValueError):
        probe.check_rows(rows)


def test_the_probe_names_this_file_and_selects_only_the_row_tests() -> None:
    assert probe.TEST_FILE.endswith("benchmarks/tests/test_land_reach_share_probe.py")
    assert Path(__file__).as_posix().endswith(probe.TEST_FILE)
    assert land_resume.queue_dir is not None
    assert probe.ROW_SELECTOR in test_slow_judge_probe_row.__name__ and probe.ROW_SELECTOR in test_resume_probe_row.__name__
