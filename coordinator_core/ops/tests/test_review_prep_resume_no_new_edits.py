"""review.prep on a resume with no new edit still slices the lineage's own uncommitted work.

The hunk sits in the worktree, recorded only by a grandparent of the resumed run (the intermediate attempt
chained nothing). The grandparent is the run's own earlier attempt, so the path is sliced, never dropped to
a ``{error: null, slices: []}`` reply; a record of a run outside the lineage still drops it.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import git_objects
from coordinator_core.testing import git_setup
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops import review_prep as rp
from coordinator_core.ops import warp_run_deliverable
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.session import claim_index, liveness
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

GRAND = "warp-2026-12-09-lineage-3a2a1f-20261210T163733-3eafad"
PARENT = "warp-2026-12-09-lineage-3a2a1f-20261210T164722-5003f3"
RUN = "warp-2026-12-09-lineage-3a2a1f-20261210T165702-0981ad"
STRANGER = "warp-2026-12-09-other-work-111111-20261210T150000-aaaaaa"
SESSION = "sess-own"
OWN = "pkg/own.py"
OWN_LINE = "ENTRY_01 = 'own'"
BASE_LINES = [f"ENTRY_{i:02d} = 'seed'" for i in range(1, 21)]


class _Found(dict):
    recorded_kind = None


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _text(lines: list) -> str:
    return "\n".join(lines) + "\n"


def _record(repo: Path, run_id: str, **doc: object) -> Path:
    rdir = record_dir(repo, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"review_declared_paths": [OWN]}), encoding="utf-8")
    (rdir / "run.json").write_text(json.dumps(doc), encoding="utf-8")
    return rdir


def _recorded_blob(repo: Path, rdir: Path) -> None:
    blob = git_objects.write_object(
        resolve_git_common_dir(repo), b"blob", _text([OWN_LINE, *BASE_LINES[1:]]).encode("utf-8")
    )
    (rdir / "touched-blobs.json").write_text(
        json.dumps({OWN: {"base": _git(repo, "rev-parse", "HEAD").strip(), "run": blob}}), encoding="utf-8"
    )


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    for rel, text in {OWN: _text(BASE_LINES), "docs/plans/p.md": "---\nplan_id: pln-test-1\n---\n\n# p\n"}.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    (tmp_path / OWN).write_text(_text([OWN_LINE, *BASE_LINES[1:]]), encoding="utf-8")
    _record(tmp_path, RUN, resumed_from=PARENT)
    _record(tmp_path, PARENT, resumed_from=GRAND)
    monkeypatch.setattr(claim_index, "lookup", lambda paths, **kw: _Found({p: [] for p in paths}))
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: False)
    monkeypatch.setattr(liveness, "session_abandoned", lambda sid, cwd=None: False)
    monkeypatch.setattr(warp_run_deliverable, "live_run_write_claims", lambda *a, **kw: {})
    return tmp_path


def _prep(repo: Path) -> dict:
    return rp._handler(
        {
            "run_id": RUN,
            "base": _git(repo, "rev-parse", "HEAD").strip(),
            "worktree": True,
            "plan_path": "docs/plans/p.md",
            "session_id": SESSION,
        },
        repo,
    )


def test_a_hunk_recorded_only_by_a_lineage_grandparent_is_sliced(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    grand = _record(repo, GRAND)
    _recorded_blob(repo, grand)
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda root, rid, plan, paths: {})

    reply = _prep(repo)

    assert reply["error"] is None, reply
    assert [f for s in reply["slices"] for f in s["files"]] == [OWN], reply
    assert f"+{OWN_LINE}" in Path(reply["whole_diff_path"]).read_text(encoding="utf-8")


def test_a_hunk_recorded_only_by_a_run_outside_the_lineage_is_still_dropped(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stranger = _record(repo, STRANGER)
    _recorded_blob(repo, stranger)
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda root, rid, plan, paths: {OWN: STRANGER})

    reply = _prep(repo)

    assert reply["slices"] == [], reply
    assert OWN in reply["foreign_claims"], reply


def test_a_lineage_run_is_kin_only_through_the_resumed_from_chain(repo: Path) -> None:
    assert rp.run_lineage(repo, RUN) >= {RUN, PARENT, GRAND}
    assert STRANGER not in rp.run_lineage(repo, RUN)
