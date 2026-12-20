"""A pinned run's host re-verify leg and review.reverify inventory select only the listed tests."""

from __future__ import annotations

from coordinator_core.ops import review_reverify
from coordinator_core.ops.dispatch_emit import exact_tests
from coordinator_core.ops.review_mint import execute_review as er
from coordinator_core.ops.workflow_fire import headless

_PARAMS = {"base": "a" * 40, "slice_prefixes": ["prep"], "run_key": "review-key"}


def _repo(tmp_path):
    repo = tmp_path / "product"
    repo.mkdir()
    for name in ("test_a.py", "test_b.py", "test_c.py"):
        (repo / name).write_text("def test_x():\n    pass\n", encoding="utf-8")
    return repo


def _inventory(monkeypatch, **fields):
    monkeypatch.setattr(headless, "_invoke_source", lambda *_args: {"inventories": [{
        "edited": ["module.py"], "created": [], "owned": ["test_a.py", "test_b.py"],
        "tripwires": ["test_c.py"], "tripwires_not_selected": [], "error": None, **fields,
    }], "error": None})


def _capture(monkeypatch):
    seen: list[list[str]] = []

    def fake(repo, output, artifacts, targets, *args, **kwargs):
        seen.append(list(targets))
        return 0, {"status": "pass", "status_after": "pass", "tests_run": len(targets)}

    monkeypatch.setattr(headless, "_run_pinned_test_leg", fake)
    return seen


def _leg(repo, tmp_path, params=None):
    return headless._reverify_test_leg(params or _PARAMS, str(repo), tmp_path / "operations", 30)


def test_pinned_run_runs_only_listed_tests_and_reports_the_rest_not_run(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    exact_tests.write_pin(repo, "review-key", ["test_a.py"])
    _inventory(monkeypatch)
    seen = _capture(monkeypatch)
    result = _leg(repo, tmp_path)
    assert seen == [["test_a.py"]]
    assert result["status_before"] == "pass"
    assert set(result["not_run"]) == {"test_b.py", "test_c.py"}


def test_a_listed_node_id_runs_as_that_node(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    exact_tests.write_pin(repo, "review-key", ["test_b.py::test_x"])
    _inventory(monkeypatch)
    seen = _capture(monkeypatch)
    result = _leg(repo, tmp_path)
    assert seen == [["test_b.py::test_x"]]
    assert set(result["not_run"]) == {"test_a.py", "test_c.py"}


def test_unpinned_run_still_runs_every_owned_test_and_tripwire(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _inventory(monkeypatch)
    seen = _capture(monkeypatch)
    result = _leg(repo, tmp_path)
    assert seen == [["test_a.py", "test_b.py", "test_c.py"]]
    assert result["not_run"] == []


def test_edit_with_no_listed_test_runs_nothing_and_is_not_a_pass(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    (repo / "test_elsewhere.py").write_text("def test_y():\n    pass\n", encoding="utf-8")
    exact_tests.write_pin(repo, "review-key", ["test_elsewhere.py"])
    _inventory(monkeypatch)
    seen = _capture(monkeypatch)
    result = _leg(repo, tmp_path)
    assert seen == []
    assert result["status_before"] == "indeterminate"
    assert "exact test list" in result["reverify_error"]
    assert set(result["not_run"]) == {"test_a.py", "test_b.py", "test_c.py"}


def test_exact_run_id_param_selects_the_pin_over_run_key(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    exact_tests.write_pin(repo, "ask-run", ["test_b.py"])
    _inventory(monkeypatch)
    seen = _capture(monkeypatch)
    _leg(repo, tmp_path, {**_PARAMS, "exact_run_id": "ask-run"})
    assert seen == [["test_b.py"]]


def test_unreadable_pin_runs_nothing(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    path = exact_tests.write_pin(repo, "review-key", ["test_a.py"])
    path.write_text("{not json", encoding="utf-8")
    _inventory(monkeypatch)
    seen = _capture(monkeypatch)
    result = _leg(repo, tmp_path)
    assert seen == []
    assert result["status_before"] == "indeterminate"
    assert "unreadable" in result["reverify_error"]


def test_inventory_op_drops_unlisted_owners_and_tripwires_into_not_selected(tmp_path):
    repo = _repo(tmp_path)
    exact_tests.write_pin(repo, "ask-run", ["test_a.py"])
    picked = {"owned": ["test_a.py", "test_b.py"], "tripwires": ["test_c.py"],
              "tripwires_not_selected": ["test_old.py"], "notice": ""}
    narrowed, error = review_reverify._narrow_to_exact_list(repo, picked, "ask-run")
    assert error is None
    assert narrowed["owned"] == ["test_a.py"]
    assert narrowed["tripwires"] == []
    assert narrowed["tripwires_not_selected"] == ["test_old.py", "test_b.py", "test_c.py"]
    same, _ = review_reverify._narrow_to_exact_list(repo, picked, "no-such-run")
    assert same is picked


def test_inventory_op_reports_an_unreadable_pin_and_selects_nothing(tmp_path):
    repo = _repo(tmp_path)
    exact_tests.write_pin(repo, "ask-run", ["test_a.py"]).write_text("junk", encoding="utf-8")
    picked = {"owned": ["test_a.py"], "tripwires": [], "tripwires_not_selected": [], "notice": ""}
    narrowed, error = review_reverify._narrow_to_exact_list(repo, picked, "ask-run")
    assert narrowed["owned"] == [] and error


_KW = dict(base_ref="abc123", prep_slice_id="prep", plan_path="docs/plans/p.md", run_base_sha="deadbeef",
           prompt_head="HEAD", host_degraded=False, sc=lambda call, *_a: call)


def test_review_composer_carries_exact_run_id_and_the_run_only_sentence(tmp_path):
    repo = _repo(tmp_path)
    block = er._reverify_phase(**_KW, repo_root=str(repo), run_key="review-key", exact_run_id="ask-run")[1]
    assert '"exact_run_id":"ask-run"' in block
    assert "run only the tests named here" in block
    plain = er._reverify_phase(**_KW, repo_root=str(repo), run_key="review-key")[1]
    assert "exact_run_id" not in plain
    assert "run only the tests named here" not in plain


def test_review_composer_reads_the_pin_for_its_own_run_key(tmp_path):
    repo = _repo(tmp_path)
    exact_tests.write_pin(repo, "review-key", ["test_a.py"])
    block = er._reverify_phase(**_KW, repo_root=str(repo), run_key="review-key")[1]
    assert "run only the tests named here" in block
