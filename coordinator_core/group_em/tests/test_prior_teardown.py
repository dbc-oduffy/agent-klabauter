"""Tests for group_em.prior_teardown: reconcile a repo's dead earlier runs, never refuse."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from coordinator_core.group_em import admission_post, prior_teardown

_HOST_PATH = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "lib" / "box_memory_host.py"


def _host():
    spec = importlib.util.spec_from_file_location("box_memory_host_prior_teardown_test", _HOST_PATH)
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write(path: Path, *lines: dict) -> None:
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")


def _start(run: str, pids, repo="goalnet", sid="s-old") -> dict:
    line = {"phase": "START", "session_id": sid, "run": run, "pids": pids}
    if repo is not None:
        line["repo"] = repo
    return line


def _lines(path: Path) -> list[dict]:
    return [json.loads(t) for t in path.read_text(encoding="utf-8").splitlines()]


def test_dead_prior_run_gets_an_end_and_is_flagged_reconciled(tmp_path: Path) -> None:
    ledger = tmp_path / "admission.jsonl"
    _write(ledger, _start("old-run", [4242]))
    flags = prior_teardown.reconcile_prior_teardowns(
        "goalnet", "new-run", admission_path=ledger, host=_host(), alive_fn=lambda pid: False
    )
    assert flags == [{"run": "old-run", "reconciled": True, "reason": "pids_dead"}]
    end = _lines(ledger)[-1]
    assert (end["phase"], end["session_id"], end["run"], end["pids"]) == ("END", "s-old", "old-run", [])
    again = prior_teardown.reconcile_prior_teardowns(
        "goalnet", "new-run", admission_path=ledger, host=_host(), alive_fn=lambda pid: False
    )
    assert again == [] and len(_lines(ledger)) == 2


def test_a_live_pid_keeps_the_run_open_and_flagged_false(tmp_path: Path) -> None:
    ledger = tmp_path / "admission.jsonl"
    _write(ledger, _start("old-run", [4242, 4243]))
    flags = prior_teardown.reconcile_prior_teardowns(
        "goalnet", "new-run", admission_path=ledger, host=_host(), alive_fn=lambda pid: pid == 4243
    )
    assert flags == [{"run": "old-run", "reconciled": False, "reason": "pid_alive"}]
    assert len(_lines(ledger)) == 1


def test_undecidable_pids_are_flagged_false_never_reconciled(tmp_path: Path) -> None:
    ledger = tmp_path / "admission.jsonl"
    _write(ledger, _start("no-pids", []), _start("bad-pid", ["x"], sid="s2"))
    flags = prior_teardown.reconcile_prior_teardowns(
        "goalnet", "new-run", admission_path=ledger, host=_host(), alive_fn=lambda pid: False
    )
    assert {(f["run"], f["reconciled"]) for f in flags} == {("no-pids", False), ("bad-pid", False)}
    assert len(_lines(ledger)) == 2


def test_other_repo_legacy_and_own_run_starts_are_untouched(tmp_path: Path) -> None:
    ledger = tmp_path / "admission.jsonl"
    _write(
        ledger,
        _start("other-repo", [1], repo="doe", sid="a"),
        _start("legacy", [2], repo=None, sid="b"),
        _start("new-run", [3], sid="c"),
        {"phase": "END", "session_id": "d", "run": "closed", "pids": []},
        _start("closed", [4], sid="d"),
    )
    _write_before = len(_lines(ledger))
    flags = prior_teardown.reconcile_prior_teardowns(
        "goalnet", "new-run", admission_path=ledger, host=_host(), alive_fn=lambda pid: False
    )
    assert [f["run"] for f in flags] == ["closed"]
    assert len(_lines(ledger)) == _write_before + 1


def test_no_repo_or_missing_ledger_or_broken_host_returns_empty_and_never_raises(tmp_path: Path) -> None:
    assert prior_teardown.reconcile_prior_teardowns(None, "r", admission_path=tmp_path / "x") == []
    assert prior_teardown.reconcile_prior_teardowns("goalnet", "r", admission_path=tmp_path / "x", host=_host()) == []
    ledger = tmp_path / "admission.jsonl"
    _write(ledger, _start("old-run", [4242]))
    assert prior_teardown.reconcile_prior_teardowns("goalnet", "r", admission_path=ledger, host=object()) == []


def test_resolve_repo_prefers_the_param_then_the_registry_cwd(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.group_em import session_registry

    root = tmp_path / "goalnet"
    (root / ".git").mkdir(parents=True)
    (root / "sub").mkdir()
    row = session_registry.RegistryRow("s1", "n", 1, str(root / "sub"), "")
    monkeypatch.setattr(session_registry, "find_registry_row", lambda sid, directory=None: row)
    assert prior_teardown.resolve_repo("s1", "explicit") == "explicit"
    assert prior_teardown.resolve_repo("s1") == "goalnet"
    monkeypatch.setattr(session_registry, "find_registry_row", lambda sid, directory=None: None)
    assert prior_teardown.resolve_repo("s1") is None


def test_start_line_carries_repo_and_end_does_not(tmp_path: Path) -> None:
    box = tmp_path / "state" / "group-em"
    start = admission_post.post("START", "s1", [], run="r1", directory=box, require_holder=False, repo="goalnet")
    end = admission_post.post("END", "s1", [], run="r1", directory=box, require_holder=False, repo="goalnet")
    assert start["delivered"] and end["delivered"]
    rows = _lines(admission_post.admission_path(box))
    assert rows[0]["repo"] == "goalnet" and "repo" not in rows[1]
