"""A re-fired dispatch.ask_stage re-evaluates `slot_withheld` against the current slot grant and the
sizing-wide order: a changed input is a receipt miss and restages; unchanged inputs stay `already_staged`."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
import yaml

from coordinator_core.group_em import nomination, session_registry, slot_grant
from coordinator_core.ops.dispatch_emit import ask_stage, kept_work, resume_snapshot
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_order
from coordinator_core.ops.dispatch_emit.ask_stage import _handler
from coordinator_core.ops.dispatch_emit.emit import _dispatch_report_path
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import read_stage_reply

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "warp-2026-11-02-s-20261102T200256-bf0de2"
PRED = "warp-2026-11-02-s-20261102T190000-aaaaaa"
SIZING_REL = "state/sizings/2026-11-02-s.yaml"
PLAN_REL = "docs/plans/2026-11-02-p.md"
HOLDER, GRANTEE = "sid-holder", "sid-grantee"

_PLAN = f"""---
title: p
created: 2026-11-02
deliverable_id: dlv-slot-abc123
sizing_object: {SIZING_REL}
---

# p

## Tasks

```yaml plan-tasks
- id: C1
  title: first
  change_kind: code-edit
  surface: pkg/a.py
  writes:
    - pkg/a.py
- id: C3
  title: third
  change_kind: code-edit
  surface: pkg/a.py
  writes:
    - pkg/a.py
- id: S1
  title: slot row
  change_kind: code-edit
  surface: pkg/s.py
  needs_slot: true
  writes:
    - pkg/s.py
```
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / PLAN_REL).parent.mkdir(parents=True)
    (tmp_path / PLAN_REL).write_text(_PLAN, encoding="utf-8", newline="\n")
    (tmp_path / SIZING_REL).parent.mkdir(parents=True)
    doc = {
        "schema": "sizing-object", "name": "slot fixture", "intent": "exercise the slot refresh", "plan": PLAN_REL,
        "estimate": {"tshirt": "XS", "provisional": True}, "route": "dispatch", "detents": [],
        "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": "dlv-slot-abc123", "interaction_mode": "pm",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-01", "mode": "pm"}},
    }
    (tmp_path / SIZING_REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    write_run_scripts(tmp_path, RUN, PRED)
    for run in (PRED, RUN):
        rl.start(tmp_path, run)
        rl.bind(tmp_path, run, SIZING_REL)
    return tmp_path


class _Grants:
    """The grants directory and the run labels each stage-time `check_slot_grant` read named."""

    def __init__(self, directory: Path, reads: list) -> None:
        self.directory, self.reads = directory, reads


@pytest.fixture
def grants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> "_Grants":
    """A tmp grants dir with a live verified box holder; the stage's grant read is pointed at it."""
    records = tmp_path / "group-em"
    records.mkdir()
    cwd = str(tmp_path)
    live = {HOLDER, GRANTEE}
    monkeypatch.setattr(nomination, "entry_status", lambda *a, **k: {"status": "verified"})
    monkeypatch.setattr(
        nomination, "is_live", lambda rec: nomination.LivenessResult(rec.get("session_id") in live, "live")
    )
    monkeypatch.setattr(slot_grant, "session_live", lambda sid, cwd=None: sid in live)
    monkeypatch.setattr(
        session_registry, "read_rows",
        lambda directory=None: [
            session_registry.RegistryRow(session_id=s, name=s, pid=1, cwd=cwd, status="") for s in sorted(live)
        ],
    )
    monkeypatch.setenv("COORDINATOR_SESSION_ID", HOLDER)
    nomination.claim(cwd, HOLDER, directory=records, prompt_id="p-1")
    real = slot_grant.check_slot_grant
    reads: list[str] = []

    def _check(session_id, run, directory=None, now=None, peak_mb=None):
        reads.append(run)
        return real(session_id, run, records, now, peak_mb=peak_mb)

    monkeypatch.setattr(slot_grant, "check_slot_grant", _check)
    return _Grants(records, reads)


def _issue(grants: "_Grants", run: str = RUN, peak: int = 4096) -> None:
    result = slot_grant.issue_slot_grant(GRANTEE, run, peak, "slot ruled", directory=grants.directory, now=time.time())
    assert result.ok, result


def _stage(repo: Path, run: str = RUN) -> tuple[dict, dict]:
    params = {"run_id": run, "plan_path": PLAN_REL, "session_id": GRANTEE}
    raw = _handler(params, repo_root=repo)
    return raw, read_stage_reply(repo, raw)


def _withheld(manifest: dict) -> list[str]:
    return [s["id"] for s in manifest.get("slot_withheld", [])]


def test_grant_after_manifest_releases_withheld_row(repo, grants):
    raw, first = _stage(repo)
    assert "already_staged" not in raw and _withheld(first) == ["S1"]
    _issue(grants)
    raw, second = _stage(repo)
    assert "already_staged" not in raw
    assert _withheld(second) == []
    assert "S1" in {r["id"] for r in second["rows"]}


def test_unchanged_grant_and_order_stay_already_staged(repo, grants):
    _stage(repo)
    raw, _ = _stage(repo)
    assert raw.get("already_staged") is True
    _issue(grants)
    _stage(repo)
    raw, _ = _stage(repo)
    assert raw.get("already_staged") is True


def test_a_revoked_or_uncovering_grant_keeps_the_row_withheld(repo, grants):
    _issue(grants, peak=1024)
    monkey_peak = repo / PLAN_REL
    monkey_peak.write_text(
        _PLAN.replace("  needs_slot: true\n", "  needs_slot: true\n  leg:\n    expected_peak_gib: 8\n"),
        encoding="utf-8", newline="\n",
    )
    _, manifest = _stage(repo)
    assert _withheld(manifest) == ["S1"]


def test_the_grant_read_is_skipped_when_no_row_needs_a_slot(repo, grants):
    (repo / PLAN_REL).write_text(_PLAN.replace("  needs_slot: true\n", ""), encoding="utf-8", newline="\n")
    _stage(repo)
    raw, _ = _stage(repo)
    assert raw.get("already_staged") is True
    assert grants.reads == []


def test_the_stage_grant_read_counts_as_the_grantees_first_read_and_happens_once_per_refire(repo, grants, monkeypatch):
    """check_slot_grant is not pure: the grantee's first read writes the receipt that starts START_WINDOW_S."""
    _issue(grants)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", GRANTEE)
    receipts = grants.directory / "slot-receipts"
    assert not list(receipts.rglob("*.json"))
    _stage(repo)
    assert len(list(receipts.rglob("*.json"))) == 1
    assert grants.reads == [RUN]


def test_an_unreadable_grant_reads_as_not_granted(repo, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(slot_grant, "check_slot_grant", boom)
    raw = {"S1": {"id": "S1", "needs_slot": True, "title": "t"}}
    assert ask_stage._slot_granted_ids(RUN, GRANTEE, raw) == frozenset()


def test_a_typed_order_on_a_predecessor_run_misses_the_receipt_and_restages_in_that_order(repo, grants):
    raw, first = _stage(repo)
    waves = {r["id"]: r["wave"] for r in first["rows"]}
    assert waves["C1"] < waves["C3"]
    run_order.record(rl.run_dir(repo, PRED), ["C3"], "2026-11-02T19:30:00Z")
    raw, second = _stage(repo)
    assert "already_staged" not in raw
    waves = {r["id"]: r["wave"] for r in second["rows"]}
    assert waves["C3"] < waves["C1"]
    assert second["applied_order"] == ["C3"]


_KEPT_PLAN = """---
title: p
---

# p

## Tasks

```yaml plan-tasks
- id: C1
  title: kept
  change_kind: doc-edit
  surface: docs/x/C1.md
  writes:
    - docs/x/C1.md
- id: S1
  title: slot row
  change_kind: doc-edit
  surface: docs/x/S1.md
  needs_slot: true
  writes:
    - docs/x/S1.md
```
"""


def test_a_kept_row_stays_kept_from_after_the_grant_refresh(tmp_path, grants):
    kept_plan = "docs/plans/p.md"
    kept_run = "r1"
    (tmp_path / ".git").mkdir()
    (tmp_path / kept_plan).parent.mkdir(parents=True)
    (tmp_path / kept_plan).write_text(_KEPT_PLAN, encoding="utf-8", newline="\n")
    write_run_scripts(tmp_path, "r2")
    for rel, text in (("docs/x/C1.md", "bytes"), (_dispatch_report_path(kept_plan, "C1"), "DONE: C1")):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    kept_work.write(
        tmp_path / "state/warp" / kept_run,
        {"C1": {"paths": {"docs/x/C1.md": kept_work.fingerprint(tmp_path, "docs/x/C1.md")}}},
        None,
    )
    resume_snapshot.write(tmp_path, "r2", kept_plan, [], ["C1", "S1"], kept=("C1",), kept_run=kept_run)
    params = {"run_id": "r2", "plan_path": kept_plan, "only_rows": ["C1", "S1"], "session_id": GRANTEE}
    first = read_stage_reply(tmp_path, _handler(params, repo_root=tmp_path))
    assert {r["id"]: r.get("kept_from") for r in first["rows"]}["C1"] == kept_run
    assert _withheld(first) == ["S1"]
    _issue(grants, run="r2")
    raw = _handler(params, repo_root=tmp_path)
    second = read_stage_reply(tmp_path, raw)
    assert "already_staged" not in raw
    assert _withheld(second) == []
    assert {r["id"]: r.get("kept_from") for r in second["rows"]}["C1"] == kept_run
