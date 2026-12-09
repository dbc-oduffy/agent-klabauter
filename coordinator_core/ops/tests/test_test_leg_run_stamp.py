"""`test_leg_run.main` stamps the leg it writes with when measurement started and the commit it measured."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from coordinator_core.git import git_state
from coordinator_core.ops import test_leg_run as tlr

OLD, NEW, MIRROR = "a" * 40, "b" * 40, "c" * 40


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    return repo


def _main(repo: Path, out: Path, *extra: str) -> dict:
    tlr.main(["--repo-root", str(repo), *extra, "--out", str(out), "--", "tests/test_x.py"])
    return json.loads(out.read_text(encoding="utf-8"))


def _advancing_head(monkeypatch):
    """HEAD reads OLD until a leg run starts, then NEW: a commit landed while the leg ran."""
    state = {"ran": False}
    monkeypatch.setattr(git_state, "head_sha", lambda *_a, **_k: NEW if state["ran"] else OLD)
    return state


def test_default_args_stamp_measured_at_and_the_head_read_before_the_run(tmp_path, monkeypatch):
    state = _advancing_head(monkeypatch)
    seen = {}

    def fake_run(*_a, **_k):
        state["ran"] = True
        seen["after"] = datetime.now(timezone.utc)
        return {"status": "pass", "status_after": "pass", "tests_run": 1, "over_budget": False}

    monkeypatch.setattr(tlr, "run", fake_run)
    before = datetime.now(timezone.utc)
    data = _main(_repo(tmp_path), tmp_path / "o.json")
    assert data["head_sha"] == OLD
    measured = datetime.fromisoformat(data["measured_at"])
    assert before <= measured <= seen["after"]


def test_the_mirror_commit_the_leg_measured_wins_over_the_pre_run_head(tmp_path, monkeypatch):
    _advancing_head(monkeypatch)
    monkeypatch.setattr(tlr, "run", lambda *_a, **_k: {
        "status": "pass", "status_after": "pass", "tests_run": 1, "over_budget": False,
        "own_tree": {"at": MIRROR, "overlaid": []}})
    assert _main(_repo(tmp_path), tmp_path / "o.json")["head_sha"] == MIRROR


def test_an_explicit_head_sha_is_stamped_as_given(tmp_path, monkeypatch):
    _advancing_head(monkeypatch)
    monkeypatch.setattr(tlr, "run", lambda *_a, **_k: {
        "status": "pass", "status_after": "pass", "tests_run": 1, "over_budget": False})
    assert _main(_repo(tmp_path), tmp_path / "o.json", "--head-sha", "d" * 40)["head_sha"] == "d" * 40


def test_a_no_repo_record_carries_measured_at_and_a_null_head(tmp_path):
    out = tmp_path / "o.json"
    tlr.main(["--repo-root", str(tmp_path / "nowhere"), "--out", str(out), "--", "tests/test_x.py"])
    data = json.loads(out.read_text(encoding="utf-8"))
    assert datetime.fromisoformat(data["measured_at"]) and data["head_sha"] is None


def test_a_measured_record_error_stamps_measured_at_and_never_the_live_head(tmp_path, monkeypatch):
    _advancing_head(monkeypatch)
    out = tmp_path / "o.json"
    tlr.main(["--repo-root", str(_repo(tmp_path)), "--measured", "--run-id", "no-such-run",
              "--out", str(out), "--", "tests/test_x.py"])
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["status"] == "error" and datetime.fromisoformat(data["measured_at"])
    assert data["head_sha"] is None


def test_an_empty_selection_record_carries_the_stamp_of_the_head_it_read(tmp_path, monkeypatch):
    _advancing_head(monkeypatch)
    monkeypatch.setattr(tlr, "_derive_targets", lambda *_a, **_k: [])
    out = tmp_path / "o.json"
    tlr.main(["--repo-root", str(_repo(tmp_path)), "--base-sha", "e" * 40, "--out", str(out), "--"])
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["status"] == "error" and data["status_after"] == "fail"
    assert data["head_sha"] == OLD and datetime.fromisoformat(data["measured_at"])


def test_a_measured_empty_selection_carries_the_measured_sha(tmp_path, monkeypatch):
    _advancing_head(monkeypatch)
    monkeypatch.setattr(tlr, "_derive_targets", lambda *_a, **_k: [])
    repo = _repo(tmp_path)
    record = repo / "state" / "warp" / "r1"
    record.mkdir(parents=True)
    (record / "measured-rev.json").write_text(json.dumps({"sha": MIRROR}), encoding="utf-8")
    out = tmp_path / "o.json"
    tlr.main(["--repo-root", str(repo), "--measured", "--run-id", "r1", "--base-sha", "e" * 40,
              "--out", str(out), "--"])
    assert json.loads(out.read_text(encoding="utf-8"))["head_sha"] == MIRROR


def _stamped(tmp_path, monkeypatch, result: dict) -> dict:
    _advancing_head(monkeypatch)
    monkeypatch.setattr(tlr, "run", lambda *_a, **_k: result)
    return _main(_repo(tmp_path), tmp_path / "o.json")


def test_a_green_leg_stamps_tests_ran_at_and_ledger_freshness_reads_it(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import ledger_test_freshness as ltf

    repo = tmp_path / "w"
    repo.mkdir()
    (repo / "m.py").write_text("x = 1\n", encoding="utf-8")
    before = datetime.now(timezone.utc)
    data = _stamped(tmp_path, monkeypatch, {
        "status": "pass", "status_after": "pass", "tests_run": 94, "over_budget": False})
    stamp = datetime.fromisoformat(data[ltf.TESTS_RAN_AT_KEY])
    assert before <= stamp <= datetime.now(timezone.utc)
    assert ltf.stale_tests_refusal(repo, ["m.py"], {ltf.TESTS_RAN_AT_KEY: data[ltf.TESTS_RAN_AT_KEY]}) is None
    assert ltf.stale_tests_refusal(repo, ["m.py"], {}) is not None


def test_a_red_or_empty_or_over_budget_leg_stamps_no_tests_ran_at(tmp_path, monkeypatch):
    for n, result in enumerate((
        {"status": "fail", "status_after": "fail", "tests_run": 2, "over_budget": False},
        {"status": "error", "status_after": "fail", "tests_run": 0, "over_budget": False},
        {"status": "pass", "status_after": "pass", "tests_run": 3, "over_budget": True},
    )):
        assert "tests_ran_at" not in _stamped(tmp_path / str(n), monkeypatch, result)


def test_reverify_remeasure_stops_at_the_retry_cap_when_every_error_differs(monkeypatch):
    from coordinator_core.ops import reverify_base_measure as rbm
    from coordinator_core.ops import review_reverify as rr

    calls: list = []
    monkeypatch.setattr(rr.time, "sleep", lambda _s: None)
    monkeypatch.setattr(rbm, "measure_ids", lambda *a, **k: calls.append(a) or (set(), set(), f"down {len(calls)}"))
    answer = rr._measure_retrying("c" * 40, ["a"], Path("."))
    assert answer[2] is not None and len(calls) == rr._MEASURE_MAX_RETRIES + 1


def test_reverify_remeasures_once_on_an_error_and_keeps_a_persistent_one(monkeypatch):
    from coordinator_core.ops import reverify_base_measure as rbm
    from coordinator_core.ops import review_reverify as rr

    answers = [(set(), set(), "base export timeout"), ({"a"}, {"b"}, None)]
    calls: list = []
    monkeypatch.setattr(rbm, "measure_ids", lambda *a, **k: calls.append(a) or answers[len(calls) - 1])
    tmp_repo = Path(".")
    assert rr._measure_retrying("c" * 40, ["a", "b"], tmp_repo) == ({"a"}, {"b"}, None)
    assert len(calls) == 2
    calls.clear()
    monkeypatch.setattr(rbm, "measure_ids", lambda *a, **k: calls.append(a) or (set(), set(), "still down"))
    assert rr._measure_retrying("c" * 40, ["a"], tmp_repo)[2] == "still down" and len(calls) == 2
    calls.clear()
    monkeypatch.setattr(rbm, "measure_ids", lambda *a, **k: calls.append(a) or ({"a"}, set(), None))
    assert rr._measure_retrying("c" * 40, ["a"], tmp_repo)[0] == {"a"}
    assert len(calls) == 1
