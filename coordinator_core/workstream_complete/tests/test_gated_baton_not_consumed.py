"""A gated, uncleared baton is never consumed or counted as an unstamped run baton.

Drives the real `coordinator/bin/workstream-complete-assemble.py brief` entry
point on a git fixture holding an `awaiting_gate` handoff, blocked by an
unresolved id, that the test session holds and consumed (`predecessor-consumed`).
The pickup `jgate` answered `not-cleared` leaves the gate shut, so the close
must not ship the baton, must not list it under `unstamped_run_batons`, and
reports it under the payload's `gated_uncleared` list.

Pins both sides: an `in_flight` held baton with the same shape still ships and
still reads open.

Run: python -m pytest coordinator_core/workstream_complete/tests/test_gated_baton_not_consumed.py -q
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.pickup_assemble.tests._git_harness import git, init_repo
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_BIN = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "workstream-complete-assemble.py"
_SID = "33333333-aaaa-4bbb-8ccc-444444444444"
_BASENAME = "2026-12-16-gated-fixture.md"
_H_REL = f"state/handoffs/2026-12/{_BASENAME}"
_SHIP_ID = f"d-ship-consumed-handoff:{_BASENAME}"


def _seed(root: Path, deployment_state: str) -> None:
    handoff = root / _H_REL
    handoff.parent.mkdir(parents=True, exist_ok=True)
    handoff.write_text(
        '---\ntitle: "Gated fixture"\ncreated: 2026-12-16\nbranch: work/test/2026-01-01\n'
        'status: claimed\npredecessor: "none"\n'
        f"deployment_state: {deployment_state}\n"
        'blocked_by: ["unresolved-blocker-id"]\n'
        f"claimed_by: {_SID}\nclaimed_at: 2026-12-16T00:00:00Z\n"
        "---\n\n# Gated fixture\n\n## Acceptance criteria\n\n- [x] one\n",
        encoding="utf-8",
    )
    git(root, "add", _H_REL)
    git(root, "commit", "-m", "baton")
    claim = hub_for_common(root / ".git") / "handoff-claims" / _BASENAME
    claim.mkdir(parents=True, exist_ok=True)
    (claim / "session_id").write_text(_SID + "\n", encoding="utf-8")
    (claim / "claimed_at").write_text("2026-12-16T00:00:00Z\n", encoding="utf-8")
    (claim / "stage").write_text("apply\n", encoding="utf-8")


@pytest.fixture()
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    init_repo(root)
    return root


def _brief(repo: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.endswith("SESSION_ID")}
    env["COORDINATOR_SESSION_ID"] = _SID
    env["WSC_DISPOSITION"] = "predecessor-consumed"
    env["WSC_CONSUMED_HANDOFF"] = _H_REL
    # trap: unset, the shim routes the brief to the warm engine, which serves the installed engine, not this tree.
    env["COORDINATOR_SERVED_ENTRYPOINT"] = "1"
    proc = subprocess.run(
        [sys.executable, str(_BIN), "brief"],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
        stdin=subprocess.DEVNULL,
        **no_console_creationflags(),
    )
    try:
        return json.loads(proc.stdout)
    except ValueError:
        pytest.fail(f"brief printed no JSON (rc={proc.returncode}):\n{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}")


def _ship_ids(envelope: dict) -> list[str]:
    return [d["id"] for d in envelope["directives"] if d["id"].startswith("d-ship-consumed-handoff:")]


def test_the_gated_baton_is_not_shipped_and_not_an_unstamped_run_baton(repo):
    _seed(repo, "awaiting_gate")

    envelope = _brief(repo)

    assert envelope["gates"]["session_shape"]["disposition"] == "predecessor-consumed", envelope["gates"]["session_shape"]
    assert _SHIP_ID not in _ship_ids(envelope)
    payload = envelope["gates"]["unstamped_run_batons"]
    assert _BASENAME not in (payload.get("items") or []), payload
    assert _BASENAME in (payload.get("gated_uncleared") or []), payload


def test_an_in_flight_held_baton_is_still_shipped_and_still_open(repo):
    _seed(repo, "in_flight")

    envelope = _brief(repo)

    assert _SHIP_ID in _ship_ids(envelope)
    payload = envelope["gates"]["unstamped_run_batons"]
    assert _BASENAME in (payload.get("items") or []), payload
    assert not payload.get("gated_uncleared"), payload
