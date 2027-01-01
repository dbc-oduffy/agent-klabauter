"""Commits that leave a run's own files byte-identical keep its test leg fresh and let dispatch.land_run land it."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit import test_leg_freshness as tlf
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import RUN, repo  # noqa: F401  (fixture)
from coordinator_core.ops.dispatch_emit.tests.test_review_verdict_pins_judged_blobs import _sha, _sidecar
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.ops.dispatch_emit.tests._git_fixture import head_before_record_commits, journaled_write

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

OWN = "src/a.py"
MANIFEST = {"review_declared_paths": [OWN]}


def _finished_run(root: Path, *, head_sha: str | None = None) -> dict:
    """An authored, declared, reviewed run whose leg was measured on `head_sha` (default HEAD); the review params."""
    prod._author(root, OWN, "a = 1\n")
    prod._declare(root, OWN)
    prod._record_dir(root)
    review = {**prod.REVIEWED, **_sidecar(root, {OWN: _sha(root, OWN)})}
    measured_at, at_start = tlf.started_stamp(root, None)
    leg = tlf.stamp(
        {"status": "pass", "tests_run": 1, "tests_failed": 0},
        measured_at=measured_at, head_sha=head_sha or at_start,
    )
    prod._write(root, f"{RECORD_DIR_ROOT}/{RUN}/test-leg.json", json.dumps(leg))
    return review


def _commit(root: Path, *paths: str) -> None:
    prod._git(["add", "-A", "--", *paths], root)
    prod._git(["commit", "-q", "-m", "foreign", "--", *paths], root)


def _unrelated(root: Path, count: int = 2) -> None:
    for i in range(count):
        prod._write(root, f"other/u{i}.py", f"u = {i}\n")
        _commit(root, f"other/u{i}.py")


def _foreign_change(root: Path) -> None:
    prod._write(root, OWN, "a = 2\n")
    _commit(root, OWN)


def _candidate(root: Path) -> str:
    """A measured-rev commit: HEAD plus the run's own file, referenced by nothing."""
    env = {**os.environ, "GIT_INDEX_FILE": str(root / ".git" / "candidate-index")}

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=str(root), env=env, capture_output=True, text=True, check=True,
            **no_console_creationflags(),
        ).stdout.strip()

    git("read-tree", "HEAD")
    git("add", "--", OWN)
    return git("commit-tree", git("write-tree"), "-p", "HEAD", "-m", f"measured-rev {RUN}")


def _stale(root: Path, manifest=MANIFEST):
    return tlf.is_stale(root, RUN, manifest)


def test_unrelated_commits_keep_the_leg_fresh(repo) -> None:  # noqa: F811
    _finished_run(repo)
    _unrelated(repo)

    assert _stale(repo) is None
    halted = tlf.halt_stamp(repo / RECORD_DIR_ROOT / RUN, MANIFEST)
    assert halted["stale"] is False and halted["current_head"] != halted["head_sha"]


def test_a_foreign_commit_of_the_tested_bytes_keeps_the_leg_fresh(repo) -> None:  # noqa: F811
    _finished_run(repo)
    _commit(repo, OWN)

    assert _stale(repo) is None


@pytest.mark.parametrize("change", ["modify", "delete"])
def test_a_foreign_change_to_an_own_file_stales_the_leg_and_names_it(repo, change) -> None:  # noqa: F811
    prod._write(repo, OWN, "a = 0\n")
    _commit(repo, OWN)
    _finished_run(repo)
    if change == "modify":
        _foreign_change(repo)
    else:
        (repo / OWN).unlink()
        _commit(repo, OWN)

    assert OWN in _stale(repo)


def test_a_foreign_add_of_different_bytes_stales_the_leg(repo) -> None:  # noqa: F811
    _finished_run(repo)
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=str(repo), input="a = 9\n", capture_output=True,
        text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()
    prod._git(["update-index", "--add", "--cacheinfo", f"100644,{blob},{OWN}"], repo)
    prod._git(["commit", "-q", "-m", "foreign"], repo)

    assert OWN in _stale(repo)


def test_a_moved_head_with_no_own_paths_on_record_is_stale(repo) -> None:  # noqa: F811
    _finished_run(repo)
    _unrelated(repo)

    assert _stale(repo, manifest={}) is not None
    assert _stale(repo, manifest=None) is not None


def test_an_own_file_written_after_the_leg_is_still_stale(repo) -> None:  # noqa: F811
    _finished_run(repo)
    _unrelated(repo)
    later = datetime.now(timezone.utc).timestamp() + 60
    os.utime(repo / OWN, (later, later))

    assert "written after" in _stale(repo)


def test_a_measured_candidate_leg_follows_the_same_rule(repo) -> None:  # noqa: F811
    prod._write(repo, OWN, "a = 1\n")
    _finished_run(repo, head_sha=_candidate(repo))
    assert _stale(repo) is None
    _unrelated(repo)
    assert _stale(repo) is None
    _foreign_change(repo)
    assert f"no longer carries {OWN}" in _stale(repo)


def test_the_judgement_spawns_nothing_over_a_long_range(repo, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    _finished_run(repo)
    _unrelated(repo, 25)

    def _no_spawn(*args, **kwargs):
        raise AssertionError(f"spawned: {args}")

    monkeypatch.setattr(subprocess, "Popen", _no_spawn)
    monkeypatch.setattr(os, "system", _no_spawn)

    assert _stale(repo) is None


def test_land_run_lands_after_unrelated_commits(repo) -> None:  # noqa: F811
    review = _finished_run(repo)
    _unrelated(repo)

    out = prod._land(repo, inline_review=review)

    assert out["committed"] is True and not out.get("refused"), out


def test_land_run_refuses_after_a_foreign_commit_changes_a_run_file(repo) -> None:  # noqa: F811
    review = _finished_run(repo)
    _unrelated(repo)
    _foreign_change(repo)
    journaled_write(repo, RUN, OWN, "a = 2\nb = 3\n")
    head = prod._git(["rev-parse", "HEAD"], repo).strip()

    out = prod._land(repo, inline_review=review)

    assert out["committed"] is False and out.get("refused") == land_run.VERDICT_PIN_STALE, out
    assert out["paths"] == [OWN]
    assert head_before_record_commits(repo) == head
