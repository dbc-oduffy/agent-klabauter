"""`pickup-assemble apply` files an answered `jgate` not-cleared as declined.

Drives the real `coordinator/bin/pickup-assemble.py apply` entry point on a git
fixture holding an `awaiting_gate` handoff blocked by an unresolved id. A
`jgate` answered `not-cleared` is an answer that declines the gate: the report
carries it under `declined_judgment_points`, never `unresolved_judgment_points`.
Pins both sides: an unanswered `jgate` still reads unresolved.

Run: python -m pytest coordinator_core/pickup_assemble/tests/test_apply_jgate_not_cleared.py -q
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.pickup_assemble.tests._git_harness import git, init_repo
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_BIN = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "pickup-assemble.py"
_SID = "11111111-aaaa-4bbb-8ccc-222222222222"
_H_REL = "state/handoffs/2026-12/2026-12-16-gated-fixture.md"
_NOT_CLEARED = json.dumps({"jgate": {"disposition": "not-cleared"}})


@pytest.fixture()
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    init_repo(root)
    handoff = root / _H_REL
    handoff.parent.mkdir(parents=True)
    handoff.write_text(
        '---\ntitle: "Gated fixture"\ncreated: 2026-12-16\nbranch: work/test/2026-01-01\n'
        "status: open\npredecessor: \"none\"\ndeployment_state: awaiting_gate\n"
        'blocked_by: ["unresolved-blocker-id"]\n---\n\n# Gated fixture\n\nBody.\n',
        encoding="utf-8",
    )
    git(root, "add", _H_REL)
    git(root, "commit", "-m", "gated handoff")
    return root


def _apply(repo: Path, *extra: str) -> tuple[int, dict]:
    env = {k: v for k, v in os.environ.items() if not k.endswith("SESSION_ID")}
    env["COORDINATOR_SESSION_ID"] = _SID
    proc = subprocess.run(
        [sys.executable, str(_BIN), "apply", _H_REL, *extra],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        stdin=subprocess.DEVNULL,
        **no_console_creationflags(),
    )
    try:
        report = json.loads(proc.stdout)
    except ValueError:
        pytest.fail(f"apply printed no JSON report (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
    return proc.returncode, report


def test_jgate_answered_not_cleared_is_declined_not_unresolved(repo):
    _code, report = _apply(repo, "--decisions", _NOT_CLEARED)

    assert report.get("unresolved_judgment_points") == [], report
    assert "jgate" in report.get("declined_judgment_points", []), report


def test_an_unanswered_jgate_stays_unresolved(repo):
    _code, report = _apply(repo)

    assert "jgate" in report.get("unresolved_judgment_points", []), report
    assert "jgate" not in report.get("declined_judgment_points", []), report
