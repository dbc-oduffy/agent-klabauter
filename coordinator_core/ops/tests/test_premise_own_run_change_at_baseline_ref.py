"""A premise true at the plan's baseline_ref whose cited text the run's own rows changed is never CONTRADICTED.

A refire supersedes its predecessor and its own marker-less successor dirs sit newest, so the own-run
lookup must see through both to the run that wrote the paths.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from coordinator_core.ops import _anchor_premise as ap
from coordinator_core.testing import git_setup
from coordinator_core.ops import _own_run_premise
from coordinator_core.ops.tests.test_readiness_own_run_withheld_premise import SIZING, _repo, _reply, _row

PREDECESSOR = "warp-2026-10-28-fixture-aaaaaa-20261028T030000-cccccc"
SUCCESSOR = "warp-2026-10-28-fixture-aaaaaa-20261028T040000-dddddd"
ANCHOR = {"id": "AP1", "claim": "c", "check": {"command": "grep -c refuse mod.py", "expect": "1"}}


def _marker(root: Path, run: str, status: str, kept: dict | None = None) -> None:
    record = root / "state" / "warp" / run
    record.mkdir(parents=True, exist_ok=True)
    (record / "halted.json").write_text(json.dumps({"status": status, "sizing_rel": SIZING}), encoding="utf-8")
    if kept is not None:
        (record / "kept.json").write_text(json.dumps(kept), encoding="utf-8")


def _kept(path: str) -> dict:
    return {"chunks": {"C1": {"paths": {path: "a" * 40}}}}


def test_a_superseded_predecessor_is_still_the_own_run(tmp_path):
    _marker(tmp_path, PREDECESSOR, "superseded", kept=_kept("src/x.py"))
    assert _own_run_premise.own_run_paths(tmp_path, SIZING) == {"src/x.py": PREDECESSOR}


def test_a_markerless_refire_successor_does_not_hide_the_superseded_predecessor(tmp_path):
    _marker(tmp_path, PREDECESSOR, "superseded", kept=_kept("src/x.py"))
    (tmp_path / "state" / "warp" / SUCCESSOR).mkdir(parents=True)
    assert _own_run_premise.own_run_paths(tmp_path, SIZING) == {"src/x.py": PREDECESSOR}


def test_a_refired_run_premise_citing_its_own_edit_grades_resolves_not_contradicted(tmp_path):
    common = _repo(tmp_path)
    _marker(tmp_path, PREDECESSOR, "superseded", kept=_kept("src/x.py"))
    (tmp_path / "state" / "warp" / SUCCESSOR).mkdir(parents=True)
    reply = _reply(common, [_row("src/x.py")])
    assert reply["blocking_findings"] == 0


def test_a_premise_on_a_path_the_run_never_wrote_still_contradicts(tmp_path):
    common = _repo(tmp_path)
    _marker(tmp_path, PREDECESSOR, "superseded", kept=_kept("src/x.py"))
    reply = _reply(common, [_row("src/y.py")])
    assert reply["blocking_findings"] == 1


def _git(root: Path, *args: str) -> str:
    done = git_setup.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return done.stdout.strip()


def _baseline_repo(root: Path, base_text: str) -> str:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "mod.py").write_text(base_text, encoding="utf-8")
    _git(root, "add", "mod.py")
    _git(root, "commit", "-q", "-m", "base")
    sha = _git(root, "rev-parse", "HEAD")
    (root / "mod.py").write_text("changed by the run's own row\n", encoding="utf-8")
    return sha


def _plan(ref: str) -> str:
    return (
        f"---\nsizing_object: {SIZING}\nprime_exit_criterion:\n  statement: s\n"
        f"  falsifier:\n    baseline_ref: {ref}\n---\n# p\n"
    )


def test_an_anchor_true_at_baseline_ref_and_changed_by_the_run_reanchors(tmp_path):
    sha = _baseline_repo(tmp_path, "refuse\n")
    _marker(tmp_path, PREDECESSOR, "superseded", kept=_kept("mod.py"))
    note = ap._reanchor(ANCHOR, _plan(sha), tmp_path)
    assert note is not None and note.startswith(f"{ap.REANCHORED} {sha[:12]}")


def test_an_anchor_false_at_baseline_ref_is_not_reanchored(tmp_path):
    sha = _baseline_repo(tmp_path, "nothing here\n")
    _marker(tmp_path, PREDECESSOR, "superseded", kept=_kept("mod.py"))
    assert ap._reanchor(ANCHOR, _plan(sha), tmp_path) is None
