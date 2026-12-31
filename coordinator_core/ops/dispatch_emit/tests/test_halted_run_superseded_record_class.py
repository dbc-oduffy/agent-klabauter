"""dispatch.close_halted_run_superseded: a halted run's own record paths (its sizing) classify as ``record``."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, kept_work
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_run_superseded as op
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "warp-x-20261026T000000-abcdef"
SIZING = "state/sizings/2026-12/x-a6ad95.yaml"
HALT_AT = "2026-01-10T00:00:00Z"


def _git(repo: Path, *args: str, stdin: str | None = None, date: str | None = None) -> str:
    env = {**os.environ, "GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date} if date else None
    done = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args], cwd=str(repo),
        check=True, capture_output=True, text=True, input=stdin, env=env, **no_console_creationflags(),
    )
    return done.stdout.strip()


def _commit(repo: Path, files: dict, date: str) -> str:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "--", *files)
    _git(repo, "commit", "-q", "-m", "c", date=date)
    return _git(repo, "rev-parse", "HEAD")


def _halted(tmp_path: Path, withheld: dict, kept: bool = True) -> Path:
    _git(tmp_path, "init", "-q")
    base = _commit(tmp_path, {SIZING: "s0", "a.txt": "a0"}, "2026-01-01T00:00:00Z")
    record = tmp_path / ask_contract.RECORD_DIR_ROOT / RUN
    halted_run.write_halt_marker(record, halted=RUN, sizing_rel=SIZING, run_base_sha=base)
    ask_contract.write_run_stage_at(record, "halted", now=HALT_AT)
    halted_run.record_withheld(record, {p: "kept" for p in withheld})
    if kept:
        blobs = {p: _git(tmp_path, "hash-object", "-w", "--stdin", stdin=text) for p, text in withheld.items()}
        kept_work.write(record, {"c": {"paths": blobs}}, None)
    return record


def test_sizing_only_withheld_closes_as_record(tmp_path):
    _halted(tmp_path, {SIZING: "sizing-kept"})
    _commit(tmp_path, {"other.txt": "later"}, "2026-01-20T00:00:00Z")
    reply = op._handler({"run_id": RUN}, tmp_path)
    assert reply["ok"] is True
    assert reply["dispositions"][SIZING]["disposition"] == op.DISPOSITION_RECORD


def test_run_record_dir_path_closes_as_record(tmp_path):
    rel = f"{ask_contract.RECORD_DIR_ROOT}/{RUN}/notes.md"
    _halted(tmp_path, {rel: "notes-kept"})
    _commit(tmp_path, {"other.txt": "later"}, "2026-01-20T00:00:00Z")
    reply = op._handler({"run_id": RUN}, tmp_path)
    assert reply["ok"] is True and reply["dispositions"][rel]["disposition"] == "record"


def test_product_path_still_refuses_cannot_classify(tmp_path):
    _halted(tmp_path, {SIZING: "sizing-kept", "a.txt": "a-kept"})
    _commit(tmp_path, {"other.txt": "later"}, "2026-01-20T00:00:00Z")
    reply = op._handler({"run_id": RUN}, tmp_path)
    assert reply["ok"] is False
    assert "cannot classify 1 withheld path(s)" in reply["error"] and "a.txt" in reply["error"]
    assert SIZING not in reply["error"]


def test_product_path_alone_still_refuses(tmp_path):
    _halted(tmp_path, {"a.txt": "a-kept"})
    reply = op._handler({"run_id": RUN}, tmp_path)
    assert reply["ok"] is False and "cannot classify" in reply["error"]


def test_non_normalized_sizing_spelling_is_not_a_record(tmp_path):
    odd = "state/sizings/../sizings/2026-12/x-a6ad95.yaml"
    assert op._own_record_paths(tmp_path, tmp_path / "state" / "warp" / RUN, {"sizing_rel": odd}, [odd]) == frozenset()


def test_legacy_record_only_close_needs_no_evidence_sha(tmp_path):
    _halted(tmp_path, {SIZING: "sizing-kept"}, kept=False)
    _commit(tmp_path, {"other.txt": "later"}, "2026-01-20T00:00:00Z")
    reply = op._handler({"run_id": RUN}, tmp_path)
    assert reply["ok"] is True and reply["dispositions"][SIZING]["disposition"] == "record"


def test_legacy_product_path_still_needs_evidence_sha(tmp_path):
    _halted(tmp_path, {SIZING: "sizing-kept", "a.txt": "a-kept"}, kept=False)
    reply = op._handler({"run_id": RUN}, tmp_path)
    assert reply["ok"] is False and "evidence_shas" in reply["error"]
