"""One `out_of_ask_holds` scan reads the run's manifest and measured record once, whatever the path count."""

from __future__ import annotations

import json
import sys

import pytest

from coordinator_core.ops.dispatch_emit import peer_hunk_gate
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
from coordinator_core.ops.dispatch_emit.tests.test_peer_hunk_gate import (  # noqa: F401
    OWN, SELF, _declare, _record, repo,
)
from coordinator_core.ops.dispatch_emit.tests.test_peer_hunk_gate_foreign_hunk_finding import (
    BASE, OWN_EDIT, PEER_EDIT, _git,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PATHS = [f"pkg/mod_{i}.py" for i in range(4)]
CLEAN = PATHS[-1]

_OPENED: list | None = None


def _audit(event: str, args: tuple) -> None:
    if _OPENED is not None and event == "open" and args and isinstance(args[0], str):
        _OPENED.append(args[0].replace("\\", "/"))


sys.addaudithook(_audit)


def test_each_record_opens_once_over_many_paths_with_the_same_verdicts(repo) -> None:
    global _OPENED
    (repo / "pkg").mkdir(parents=True, exist_ok=True)
    for path in PATHS:
        (repo / path).write_bytes(BASE.encode())
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    blobs = {p: _git(repo, "hash-object", "-w", p) for p in PATHS}
    manifest = _declare(repo, OWN, *PATHS) / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**data, "write_baseline": blobs}), encoding="utf-8")

    for path in PATHS:
        (repo / path).write_bytes(OWN_EDIT.encode())
    measured = {p: _git(repo, "hash-object", "-w", p) for p in PATHS}
    record = measured_rev_record_path(repo, OWN)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"blobs": measured}), encoding="utf-8")
    for path in PATHS[:-1]:
        (repo / path).write_bytes(PEER_EDIT.encode())

    _record(repo, OWN, "rev-1")
    rows = [{"id": f"f{i}", "file": p, "summary": "s", "severity": "major"} for i, p in enumerate(PATHS)]
    (repo / ".coordinator-local" / "subagent-share" / SELF / "rev-1.md").write_text(
        f"---\nagent_type: reviewer\n---\n\n## Findings Ledger\n\n```json\n{json.dumps(rows)}\n```\n", encoding="utf-8"
    )

    _OPENED = []
    try:
        holds = peer_hunk_gate.out_of_ask_holds(repo, SELF, OWN, PATHS)
        opened = list(_OPENED)
    finally:
        _OPENED = None

    assert [h[0] for h in holds] == PATHS[:-1]
    assert CLEAN not in [h[0] for h in holds]
    assert sum(p.endswith(f"state/warp/{OWN}/manifest.json") for p in opened) == 1
    assert sum(p.endswith(f"state/warp/{OWN}/measured-rev.json") for p in opened) == 1
