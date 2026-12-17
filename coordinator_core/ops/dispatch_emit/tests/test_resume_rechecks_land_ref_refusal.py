"""A resume re-runs the land-ref verdict for a deferred halt record, with or without a reconcile checkout."""
from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import terminal_commit
from coordinator_core.ops.dispatch_emit.tests.test_upstream_behind import commit, git, give_upstream, origin_advances

RUN = "warp-s-20261210T000000-abcdef"


def _setup(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halt_pauses, halt_resume_build, halted_record_deferred, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, record_dir
    from coordinator_core.ops.dispatch_emit.tests.test_halt_pauses import BASE, REL

    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "core.autocrlf", "false")
    commit(root, "seed")
    origin = give_upstream(root, tmp_path)
    commit(root, "shared-own.txt")
    origin_advances(root, origin, tmp_path, "theirs.txt")
    (root / "state" / "sizings").mkdir(parents=True)
    (root / "state" / "sizings" / "s.yaml").write_text("x: 1\n", encoding="utf-8")
    rd = record_dir(root, RUN)
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=REL, run_base_sha=BASE)

    def compose(r, run_id):
        (record_dir(r, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda r, run_id: None)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": False, "no_native_path": "headless"})
    params = {"script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: {"halted": "refusal", "reason": "x"}}
    assert terminal_commit._handler(params, repo_root=root / ".git")["deferred"] == "land-ref-diverged"
    assert halted_record_deferred.pending(root, RUN) == params
    return root, params


def _stub_commit(monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_record_commit

    calls: list = []
    monkeypatch.setattr(
        halted_record_commit, "commit_halted_record",
        lambda wt, rr, p: calls.append(p) or {"committed": True, "sha": "a" * 40},
    )
    return calls


def test_plain_resume_after_the_ref_cleared_commits_the_deferred_record(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_pauses, halted_record_deferred

    root, params = _setup(tmp_path, monkeypatch)
    calls = _stub_commit(monkeypatch)
    git(root, "reset", "-q", "--hard", "@{u}")

    reply = halt_pauses._resume_paused_handler({"run_id": RUN}, root / ".git")

    assert reply["exit_code"] == 0, reply
    assert reply["records"]["committed"] is True and calls == [params]
    assert halted_record_deferred.pending(root, RUN) is None


def test_plain_resume_while_the_ref_still_diverges_keeps_the_record_deferred(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_pauses, halted_record_deferred

    root, params = _setup(tmp_path, monkeypatch)
    calls = _stub_commit(monkeypatch)

    reply = halt_pauses._resume_paused_handler({"run_id": RUN}, root / ".git")

    assert reply["exit_code"] == 0, reply
    assert reply["records"]["deferred"] == "land-ref-diverged" and calls == []
    assert halted_record_deferred.pending(root, RUN) == params


def test_plain_resume_with_nothing_deferred_carries_no_records(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_pauses, halted_record_deferred

    root, _params = _setup(tmp_path, monkeypatch)
    halted_record_deferred.discard(root, RUN)

    reply = halt_pauses._resume_paused_handler({"run_id": RUN}, root / ".git")

    assert reply["exit_code"] == 0, reply
    assert "records" not in reply
