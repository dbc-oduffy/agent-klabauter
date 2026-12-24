"""The host runs reverify outside the worker's shell deadline."""

import hashlib
import json
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.ops.workflow_fire import headless
from coordinator_core.testing.tmp_git_repo import init_tmp_git_repo, tmp_git


def _pin(repo):
    (repo / "coordinator.local.md").write_text(f"---\ntargeted_test_python: {sys.executable}\n---\n", encoding="utf-8")


def test_run_diff_uses_host_test_receipt_after_worker_timeout(tmp_path, monkeypatch):
    repo = tmp_path / "product"
    repo.mkdir()
    _pin(repo)
    engine = tmp_path / "engine"
    module = engine / "coordinator_core" / "ops" / "test_leg_run.py"
    module.parent.mkdir(parents=True)
    for package in (module.parent, module.parent.parent):
        (package / "__init__.py").touch()
    module.write_text(
        "import json, pathlib, sys, pytest\n"
        "rc = pytest.main(sys.argv[sys.argv.index('--')+1:])\n"
        "assert rc == 0\n"
        "pathlib.Path(sys.argv[sys.argv.index('--out')+1]).write_text("
        "json.dumps(dict(status='pass', status_after='pass', tests_run=1)))\n"
        "pathlib.Path(sys.argv[sys.argv.index('--base-export-out')+1]).write_text("
        "'FAILED test_reviewed.py::test_other\\n{}\\n')\n",
        encoding="utf-8",
    )
    (repo / "test_reviewed.py").write_text(
        "import time\ndef test_long_leg():\n    time.sleep(10.2)\n", encoding="utf-8",
    )
    (repo / "delivery.md").touch()
    monkeypatch.setattr(headless, "_executor_root", lambda: engine)
    monkeypatch.setattr(headless, "_invoke_source", lambda *_args: {"inventories": [{
        "edited": ["module.py", "test_reviewed.py"], "created": [],
        "owned": ["test_reviewed.py", "delivery.md"], "tripwires": [],
        "tripwires_not_selected": [], "error": None, "derived_from": "run_diff",
    }], "error": None})
    start = time.monotonic()
    result = headless._reverify_test_leg(
        {"base": "a" * 40, "slice_prefixes": ["prep"], "run_key": "run"},
        str(repo), tmp_path / "operations", 30,
    )
    assert time.monotonic() - start > 10
    assert result["edited"] == ["module.py", "test_reviewed.py"]
    assert result["status_before"] == "pass"
    assert result["tests_run"] == 1
    assert result["not_run"] == ["delivery.md"]
    assert json.loads((repo / result["sidecar_path"]).read_text())["tests_run"] == 1

    assert (repo / "scratch/reverify-base-export-run.txt").read_text().startswith("FAILED ")


def test_host_verify_uses_typed_tally_and_keeps_raw_phase_output(tmp_path):
    _pin(tmp_path)
    path = tmp_path / "test_product.py"
    path.write_text("def test_ok():\n    assert True\ndef test_red():\n    assert False\n", encoding="utf-8")
    run_dir = tmp_path / "state/warp/verify-45637a"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(json.dumps({"test_targets": ["test_product.py"]}), encoding="utf-8")
    result = headless._verify_test_leg(
        {"targets": ["test_product.py"], "out_path": "state/warp/verify-45637a/test-leg.json"},
        str(tmp_path), tmp_path / "host-artifacts", 60, run_id="verify-45637a",
    )
    assert result["status"] == "fail"
    assert (result["tests_run"], result["tests_failed"]) == (2, 1)
    assert "pytest_phases" not in result
    receipt = json.loads((tmp_path / result["sidecar_path"]).read_text(encoding="utf-8"))
    phase, = receipt["pytest_phases"]
    assert phase["exit_code"] == 1
    assert phase["encoding"] == "utf-8"
    assert "1 failed, 1 passed" in phase["stdout"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_host_reverify_keeps_a_collection_import_error(tmp_path, monkeypatch):
    _pin(tmp_path)
    test = tmp_path / "test_reviewed.py"
    test.write_text("import missing_review_reverify_fixture_module\n", encoding="utf-8")
    monkeypatch.setattr(headless, "_invoke_source", lambda *_args: {"inventories": [{
        "edited": [test.name], "owned": [test.name],
    }]})

    result = headless._reverify_test_leg(
        {"base": "a" * 40, "slice_prefixes": ["prep"], "run_key": "run"},
        str(tmp_path), tmp_path / "operations", 30,
    )
    measured = json.loads((tmp_path / result["sidecar_path"]).read_text(encoding="utf-8"))
    assert result["tests_run"] == 0
    assert result["status_before"] == "indeterminate"
    assert result["zero_run_cause"] == measured["zero_run_cause"]
    assert result["import_error_text"] == measured["import_error_text"]
    assert test.name in result["import_error_text"]


def test_host_verify_rejects_other_run_and_pytest_argument_injection(tmp_path):
    import pytest

    run_dir = tmp_path / "state/warp/active"
    run_dir.mkdir(parents=True)
    manifest = run_dir / "manifest.json"
    for target in ("@arguments", "test_product.py::node\n--help"):
        manifest.write_text(json.dumps({"test_targets": [target]}))
        with pytest.raises(ValueError, match="repository-relative"):
            headless._verify_test_leg(
                {"targets": [target], "out_path": "state/warp/active/test-leg.json"},
                str(tmp_path), tmp_path / "host-artifacts", 60, run_id="active",
            )
    with pytest.raises(ValueError, match="active run"):
        headless._verify_test_leg(
            {"targets": [], "out_path": "state/warp/foreign/test-leg.json"},
            str(tmp_path), tmp_path / "host-artifacts", 60, run_id="active",
        )


def test_review_reverify_batches_prefixes_into_one_reply(tmp_path):
    from coordinator_core.ops import review_reverify

    reply = review_reverify._handler(
        {"base": "a" * 40, "slice_prefixes": ["p0", "p1"], "session_id": "s"}, tmp_path,
    )
    assert reply["error"] is None
    assert [r["snapshot_missing"] for r in reply["inventories"]] == [
        "no pre-review snapshot for p0", "no pre-review snapshot for p1",
    ]
    assert [r["error"] for r in reply["inventories"]] == [None, None]
    assert review_reverify._handler({"slice_prefixes": "p0"}, tmp_path)["error"]


def _evicted_run(tmp_path, targets, evicted):
    run_dir = tmp_path / "state/warp/r1"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(json.dumps({"test_targets": targets}), encoding="utf-8")
    (run_dir / "evicted.json").write_text(
        json.dumps({p: {"blob": "0" * 40, "head": None} for p in evicted}), encoding="utf-8",
    )
    return {"targets": targets, "out_path": "state/warp/r1/test-leg.json"}


def test_host_verify_drops_evicted_targets_and_all_evicted_is_not_a_failure(tmp_path, monkeypatch):
    seen = []

    def fake(repo, output, artifacts, targets, base, timeout, baseline_output=None):
        seen.append(list(targets))
        return 0, {"status": "pass", "tests_run": 1, "tests_failed": 0}

    monkeypatch.setattr(headless, "_run_pinned_test_leg", fake)
    params = _evicted_run(tmp_path, ["tests/test_a.py", "tests/test_b.py"], ["tests/test_a.py"])
    result = headless._verify_test_leg(params, str(tmp_path), tmp_path / "art", 60, run_id="r1")
    assert seen == [["tests/test_b.py"]] and result["status"] == "pass-with-skips"
    assert result["evicted_targets"] == ["tests/test_a.py"]
    assert [s["test"] for s in result["skipped"]] == ["tests/test_a.py"]

    seen.clear()
    params = _evicted_run(tmp_path / "all", ["tests/test_a.py"], ["tests/test_a.py"])
    result = headless._verify_test_leg(params, str(tmp_path / "all"), tmp_path / "art", 60, run_id="r1")
    assert seen == []
    assert result["status"] == "pass-with-skips" and result["tests_run"] == 0
    assert result["evicted_targets"] == ["tests/test_a.py"]


@pytest.mark.parametrize(("base_text", "parked"), [(None, False), ("restored\n", True), ("base\n", False)])
def test_an_evicted_path_is_parked_only_while_absent_or_at_its_base(tmp_path, base_text, parked):
    base = hashlib.sha1(b"blob %d\0" % len(base_text) + base_text.encode()).hexdigest() if base_text else None
    row = {"blob": "0" * 40, "head": "0" * 40, "base": base}
    assert headless._still_parked(tmp_path, "test_a.py", row) is True
    (tmp_path / "test_a.py").write_text("restored\n", encoding="utf-8")
    assert headless._still_parked(tmp_path, "test_a.py", row) is parked


def test_host_verify_keeps_the_leg_stamp_on_the_verdict_and_stamps_the_all_evicted_file(tmp_path, monkeypatch):
    stamp = {"measured_at": "2026-11-24T20:00:00+00:00", "head_sha": "c" * 40}

    def fake(repo, output, artifacts, targets, base, timeout, baseline_output=None):
        return 0, {"status": "pass", "tests_run": 1, "tests_failed": 0, **stamp}

    monkeypatch.setattr(headless, "_run_pinned_test_leg", fake)
    params = _evicted_run(tmp_path, ["tests/test_a.py"], [])
    result = headless._verify_test_leg(params, str(tmp_path), tmp_path / "art", 60, run_id="r1")
    assert {k: result[k] for k in stamp} == stamp

    params = _evicted_run(tmp_path / "all", ["tests/test_a.py"], ["tests/test_a.py"])
    result = headless._verify_test_leg(params, str(tmp_path / "all"), tmp_path / "art", 60, run_id="r1")
    saved = json.loads((tmp_path / "all" / "state/warp/r1/test-leg.json").read_text(encoding="utf-8"))
    assert result["measured_at"] and "head_sha" in result
    assert saved["measured_at"] == result["measured_at"] and saved["head_sha"] == result["head_sha"]


def test_host_verify_reports_a_missing_declared_target_as_a_skip_not_a_pass(tmp_path, monkeypatch):
    """0db00a: 19 tests passed while the run's declared regression test was absent from the tree."""
    def fake(repo, output, artifacts, targets, base, timeout, baseline_output=None):
        return 0, {"status": "pass", "tests_run": 19, "tests_failed": 0,
                   "missing_targets": ["tests/test_memory.py"]}

    monkeypatch.setattr(headless, "_run_pinned_test_leg", fake)
    params = _evicted_run(tmp_path, ["tests/test_a.py", "tests/test_memory.py"], [])
    result = headless._verify_test_leg(params, str(tmp_path), tmp_path / "art", 60, run_id="r1")
    assert result["status"] == "pass-with-skips" and result["tests_run"] == 19
    assert [s["test"] for s in result["skipped"]] == ["tests/test_memory.py"]


def _infra_run(tmp_path, targets, measured, monkeypatch):
    def fake(repo, output, artifacts, targets_, base, timeout, baseline_output=None):
        artifacts.mkdir(parents=True, exist_ok=True)
        (artifacts / "test-leg-start.json").write_text(json.dumps({"argv": ["py", "--", *targets_]}), encoding="utf-8")
        return 0, measured

    monkeypatch.setattr(headless, "_run_pinned_test_leg", fake)
    params = _evicted_run(tmp_path, targets, [])
    return headless._verify_test_leg(params, str(tmp_path), tmp_path / "art", 60, run_id="r1")


def test_host_verify_maps_pytest_exit_4_to_typed_test_infra_failure(tmp_path, monkeypatch):
    """e60147: pytest exit 4 on a missing named target read as a plain error with no named cause."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_here.py").write_text("", encoding="utf-8")
    measured = {"status": "error", "tests_run": 0, "tests_failed": 0,
                "pytest_phases": [{"exit_code": 4, "stderr": "", "stdout": ""}]}
    result = _infra_run(tmp_path, ["tests/test_here.py", "tests/test_gone.py"], measured, monkeypatch)
    infra = result["test_infra_failure"]
    assert result["status"] == "error" and infra["kind"] == "test_infra_failure"
    assert infra["pytest_exit_code"] == 4 and infra["bad_targets"] == ["tests/test_gone.py"]
    assert infra["argv"][-2:] == ["tests/test_here.py", "tests/test_gone.py"]
    assert "tests/test_gone.py" in result["summary"]


def test_host_verify_maps_pytest_exit_5_and_all_missing_to_typed_test_infra_failure(tmp_path, monkeypatch):
    measured = {"status": "error", "tests_run": 0, "pytest_phases": [{"exit_code": 5}]}
    result = _infra_run(tmp_path, ["tests/test_a.py"], measured, monkeypatch)
    assert result["status"] == "error" and result["test_infra_failure"]["pytest_exit_code"] == 5

    measured = {"status": "error", "tests_run": 0, "missing_targets": ["tests/test_a.py"]}
    result = _infra_run(tmp_path / "m", ["tests/test_a.py"], measured, monkeypatch)
    assert result["status"] == "error" and result["test_infra_failure"]["bad_targets"] == ["tests/test_a.py"]


def test_host_verify_exit_4_never_downgrades_a_run_that_ran_tests(tmp_path, monkeypatch):
    measured = {"status": "pass", "tests_run": 3, "pytest_phases": [{"exit_code": 0}]}
    result = _infra_run(tmp_path, ["tests/test_a.py"], measured, monkeypatch)
    assert "test_infra_failure" not in result and result["status"] == "pass"


def _selected_targets(tmp_path, monkeypatch, scope, owned, edited=("module.py",)):
    repo = tmp_path / "product"
    repo.mkdir()
    for name in ("test_scoped.py", "test_owned.py", "test_wire.py"):
        (repo / name).write_text("def test_x():\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(headless, "_invoke_source", lambda *_args: {"inventories": [{
        "edited": list(edited), "created": [], "owned": owned, "tripwires": ["test_wire.py"],
        "tripwires_not_selected": [], "error": None,
    }], "error": None})
    seen = []

    def _leg(_root, _out, _artifacts, selected, *_rest):
        seen.extend(selected)
        return 0, {"tests_run": len(selected), "status": "pass", "status_after": "pass"}

    monkeypatch.setattr(headless, "_run_pinned_test_leg", _leg)
    params = {"base": "a" * 40, "slice_prefixes": ["prep"], "run_key": "run"}
    if scope is not None:
        params["verify_scope_targets"] = scope
    headless._reverify_test_leg(params, str(repo), tmp_path / "operations", 30)
    return seen


def test_a_declared_verify_scope_replaces_the_whole_owned_inventory(tmp_path, monkeypatch):
    seen = _selected_targets(tmp_path, monkeypatch, {"module.py": ["test_scoped.py"]}, ["test_owned.py"])
    assert seen == ["test_scoped.py", "test_wire.py"]


def test_no_verify_scope_keeps_the_owned_inventory(tmp_path, monkeypatch):
    seen = _selected_targets(tmp_path, monkeypatch, None, ["test_owned.py"])
    assert seen == ["test_owned.py", "test_wire.py"]


def test_a_partly_scoped_edit_set_keeps_the_owned_inventory(tmp_path, monkeypatch):
    seen = _selected_targets(
        tmp_path, monkeypatch, {"module.py": ["test_scoped.py"]}, ["test_owned.py"], edited=("module.py", "other.py"),
    )
    assert seen == ["test_owned.py", "test_scoped.py", "test_wire.py"]


def _base_run(tmp_path, *, pinned, manifest_head):
    _pin(tmp_path)
    run_dir = tmp_path / "state/warp/active"
    run_dir.mkdir(parents=True)
    (tmp_path / "test_product.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (run_dir / "manifest.json").write_text(
        json.dumps({"test_targets": ["test_product.py"], "head_sha": manifest_head}), encoding="utf-8")
    if pinned:
        (tmp_path / "scratch/warp/active").mkdir(parents=True)
        (tmp_path / "scratch/warp/active/run-base").write_text(pinned + "\n", encoding="utf-8")


def _verify_with_base(tmp_path, base):
    return headless._verify_test_leg(
        {"targets": ["test_product.py"], "out_path": "state/warp/active/test-leg.json", "base": base},
        str(tmp_path), tmp_path / "host-artifacts", 60, run_id="active",
    )


def test_sibling_halt_commit_moving_manifest_head_does_not_refuse_the_pinned_base(tmp_path):
    run_base, sibling_halt = "8" * 40, "6" * 40
    _base_run(tmp_path, pinned=run_base, manifest_head=sibling_halt)
    assert _verify_with_base(tmp_path, run_base)["tests_run"] == 1


def test_a_base_that_is_not_the_pinned_base_refuses_with_a_typed_cause(tmp_path):
    import pytest

    _base_run(tmp_path, pinned="8" * 40, manifest_head="6" * 40)
    with pytest.raises(headless.RunBaseMismatch, match="run_base_mismatch") as info:
        _verify_with_base(tmp_path, "1" * 40)
    assert info.value.pinned == ["8" * 40]


def test_the_halted_record_run_base_is_accepted_beside_the_run_base_file(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_run

    run_base, halt_base = "3" * 40, "e" * 40
    _base_run(tmp_path, pinned=run_base, manifest_head="6" * 40)
    monkeypatch.setattr(halted_run, "halted_run_base", lambda _record: halt_base)
    assert _verify_with_base(tmp_path, halt_base)["tests_run"] == 1


def _commits(root):
    """`(base, head, later)` in a real repo, oldest first: base is an ancestor of head, later is not."""
    def commit(name):
        (root / name).write_text(name, encoding="utf-8")
        tmp_git(root, "add", name)
        tmp_git(root, "commit", "-q", "-m", name)
        return tmp_git(root, "rev-parse", "HEAD").stdout.strip()

    init_tmp_git_repo(root)
    return commit("base.txt"), commit("neighbour.txt"), commit("later.txt")


def _verify_outcome(tmp_path, monkeypatch, base):
    try:
        return _verify_with_base(tmp_path, base)["tests_run"], ""
    except headless.RunBaseMismatch as exc:
        return 0, str(exc)


def _reverify_outcome(tmp_path, monkeypatch, base):
    inventory = {"inventories": [{"edited": ["module.py"], "owned": ["test_product.py"]}]}
    monkeypatch.setattr(headless, "_invoke_source", lambda *_a: inventory)
    monkeypatch.setattr(headless, "_record_measured_rev", lambda *_a: ("a" * 40, None))
    monkeypatch.setattr(headless, "_run_pinned_test_leg", lambda *_a, **_k: (0, {
        "tests_run": 1, "status_after": "pass", "own_tree": {"at": "a" * 40}}))
    result = headless._reverify_test_leg(
        {"run_key": "active", "slice_prefixes": ["prep"], "base": base, "verify_scope_targets": {}},
        str(tmp_path), tmp_path / "ops", 30, run_id="active",
    )
    return result["tests_run"], result.get("reverify_error") or ""


_LEGS = pytest.mark.parametrize("leg", [_verify_outcome, _reverify_outcome], ids=["verify", "reverify"])


@_LEGS
def test_with_no_recorded_base_an_ancestor_of_the_manifest_head_is_measured(tmp_path, monkeypatch, leg):
    base, head, _later = _commits(tmp_path)
    _base_run(tmp_path, pinned=None, manifest_head=head)
    assert leg(tmp_path, monkeypatch, base) == (1, "")


@_LEGS
@pytest.mark.parametrize("which", ["non_ancestor", "unreadable", "symbolic"])
def test_with_no_recorded_base_anything_else_is_refused(tmp_path, monkeypatch, leg, which):
    _base, head, later = _commits(tmp_path)
    _base_run(tmp_path, pinned=None, manifest_head=head)
    offered = {"non_ancestor": later, "unreadable": "1" * 40, "symbolic": "HEAD~1"}[which]
    ran, error = leg(tmp_path, monkeypatch, offered)
    assert ran == 0 and "run_base_mismatch" in error


@_LEGS
def test_with_a_recorded_base_an_ancestor_is_still_refused(tmp_path, monkeypatch, leg):
    base, head, _later = _commits(tmp_path)
    _base_run(tmp_path, pinned=head, manifest_head=head)
    ran, error = leg(tmp_path, monkeypatch, base)
    assert ran == 0 and "run_base_mismatch" in error


def _fixable_run(tmp_path, monkeypatch, targets, measured, owned, on_disk=()):
    for name in on_disk:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("", encoding="utf-8")
    params = _evicted_run(tmp_path, targets, [])
    manifest = tmp_path / "state/warp/r1/manifest.json"
    manifest.write_text(json.dumps({"test_targets": targets, "review_declared_paths": owned}), encoding="utf-8")

    def fake(repo, output, artifacts, targets_, base, timeout, baseline_output=None):
        return 0, measured

    monkeypatch.setattr(headless, "_run_pinned_test_leg", fake)
    monkeypatch.setattr(headless, "_record_measured_rev", lambda *_a, **_k: (None, None))
    return headless._verify_test_leg(params, str(tmp_path), tmp_path / "art", 60, run_id="r1")["test_infra_failure"]


def test_infra_failure_is_fixable_for_a_run_owned_target_and_not_for_a_stale_missing_one(tmp_path, monkeypatch):
    measured = {"status": "error", "tests_run": 0, "pytest_phases": [{"exit_code": 5}]}
    owned = _fixable_run(tmp_path / "a", monkeypatch, ["tests/test_new.py"], measured, ["tests/test_new.py"])
    assert owned["fixable"] is True and owned["pytest_exit_code"] == 5
    stale = _fixable_run(tmp_path / "b", monkeypatch, ["tests/test_gone.py"], measured, ["tests/test_other.py"])
    assert stale["fixable"] is False
    collected_nothing = _fixable_run(
        tmp_path / "c", monkeypatch, ["tests/test_here.py"], measured, [], on_disk=["tests/test_here.py"],
    )
    assert collected_nothing["fixable"] is True
    caused = _fixable_run(
        tmp_path / "d", monkeypatch, ["tests/test_gone.py"], {**measured, "zero_run_cause": "own_delta_missing"}, [],
    )
    assert caused["fixable"] is True


_RECOVER_HARNESS = """
let _halted = null; const _runId = 'r'; const _sizingRel = null; const _planRel = null; let _legStale = null;
const _gate = { arm: 'x' }; const _reviewReused = false; const _reviewWave = []; const log = () => {}; const _usageHalted = () => false;
const _manifest = { review_declared_paths: ['tests/test_new.py'], test_targets: ['tests/test_new.py'] };
let _reviewReverify = __VERDICT__; let _infraRecovered = false;
const _calls = []; const _fixReply = __FIX__; const _reverifyReply = __REVERIFY__;
const agent = async (prompt, opts) => { _calls.push(opts.label); return opts.label === 'halt-fix' ? _fixReply : _reverifyReply; };
const _reviewInfraHalts = () => {
__HALTS__
};
_reviewInfraHalts();
__RECOVER__
console.log(JSON.stringify({ halted: _halted, calls: _calls, reverify: _reviewReverify }));
"""

_PASS = {"test": {"status_after": "pass", "failing": [], "failing_detail": [], "pre_existing": [], "reverted": []},
         "slices": []}
_FIXED = {"status": "DONE", "paths": ["tests/test_new.py"], "reason": "", "needs_paths": []}
_STUCK = {"status": "BLOCKED", "paths": [], "reason": "cannot", "needs_paths": []}


def _recover(verdict, fix, reverify):
    import shutil
    import subprocess

    import pytest

    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.win_portability import no_console_creationflags

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    recover = ask_compose._review_recover_js(
        head="H", anchor="A", session_tail="", record_dir="rec", run_id="r",
    )
    source = (
        _RECOVER_HARNESS.replace("__VERDICT__", json.dumps(verdict)).replace("__FIX__", json.dumps(fix))
        .replace("__REVERIFY__", json.dumps(reverify)).replace("__HALTS__", ask_compose._review_test_infra_halt_js(None))
        .replace("__RECOVER__", recover)
    )
    proc = subprocess.run(
        [node, "-"], input=f"(async () => {{{source}}})();", capture_output=True, text=True, timeout=60,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


_RO = {"tests_run": 0, "status_before": "indeterminate", "zero_run_cause": "run_owned_collection_failure",
       "reverify_error": "run-owned collection failure: tests/test_new.py"}


def test_a_zero_run_on_a_run_owned_target_dispatches_a_fix_leg_and_the_rerun_collects():
    out = _recover(_RO, _FIXED, _PASS)
    assert out["calls"] == ["halt-fix", "halt-reverify"]
    assert out["halted"] is None and out["reverify"]["status_after"] == "pass"


def test_a_fix_leg_that_cannot_help_pauses_without_naming_a_refire():
    out = _recover(_RO, _STUCK, _PASS)
    assert out["calls"] == ["halt-fix"]
    halted = out["halted"]
    assert halted["halted"] == "run_owned_collection_failure"
    assert "refire" not in halted["next_action"].lower() and "paused" in halted["next_action"]


def test_an_unfixable_stale_target_rederives_once_and_pauses_without_a_fix_leg():
    stale = {"tests_run": 0, "status_before": "indeterminate", "zero_run_cause": "test_infra_failure",
             "test_infra_failure": {"fixable": False, "bad_targets": ["tests/test_gone.py"]}}
    out = _recover(stale, _FIXED, {"test": {**_PASS["test"], "status_after": "indeterminate"}, "slices": []})
    assert out["calls"] == ["halt-reverify"]
    halted = out["halted"]
    assert halted["halted"] == "test_infra_failure" and "refire" not in halted["next_action"].lower()


def test_a_pytest_process_error_zero_run_gets_a_fix_leg_and_a_rerun_never_a_halt():
    verdict = {"tests_run": 0, "status_before": "indeterminate", "zero_run_cause": "pytest-process-error",
               "reverify_error": "review reverify ran zero tests (pytest-process-error)"}
    out = _recover(verdict, _FIXED, _PASS)
    assert out["calls"] == ["halt-fix", "halt-reverify"]
    assert out["halted"] is None and out["reverify"]["status_after"] == "pass"


def test_a_busy_mirror_pool_zero_run_is_rerun_without_a_fix_leg_and_proceeds():
    verdict = {"tests_run": 0, "status_before": "indeterminate", "zero_run_cause": "test_infra_failure",
               "reverify_error": "clean_export_failed: clean mirror busy (exit 2): all 4 mirror slots are held"}
    out = _recover(verdict, _STUCK, _PASS)
    assert out["calls"] == ["halt-reverify"]
    assert out["halted"] is None and out["reverify"]["status_after"] == "pass"


_TEST_LEG_HARNESS = """
let _halted = null; const _testWanted = true; let _testResult = null; const _calls = [];
const _infraFixable = (_v) => ['run_owned_collection_failure', 'pytest-process-error'].includes(_v?.zero_run_cause);
const _infraFix = async (_v) => { _calls.push('fix'); return true; };
const _verdicts = __VERDICTS__;
const _runVerify = async () => { _calls.push('verify'); return { test: _verdicts.shift() }; };
let _verify = { test: _verdicts.shift() };
(async () => {
__RERUN__
console.log(JSON.stringify({ halted: _halted, calls: _calls, test: _verify.test }));
})();
"""


def _rerun_test_leg(verdicts):
    import shutil
    import subprocess

    import pytest

    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.win_portability import no_console_creationflags

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    source = _TEST_LEG_HARNESS.replace("__VERDICTS__", json.dumps(verdicts)).replace(
        "__RERUN__", ask_compose._TEST_INFRA_FIX_RERUN_JS.replace("_emit._TEST_RESULT_VAR", "_testResult"),
    )
    proc = subprocess.run(
        [node, "-"], input=source, capture_output=True, text=True, timeout=60, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_a_zero_ran_main_test_leg_is_fixed_and_rerun_in_run_until_it_collects():
    red = {"tests_run": 0, "zero_run_cause": "run_owned_collection_failure"}
    out = _rerun_test_leg([red, {"tests_run": 7, "status": "pass"}])
    assert out["calls"] == ["fix", "verify"] and out["halted"] is None and out["test"]["tests_run"] == 7


def test_an_unfixable_zero_ran_main_test_leg_gets_no_fix_leg():
    out = _rerun_test_leg([{"tests_run": 0, "zero_run_cause": "something-else"}])
    assert out["calls"] == []


def _lineage_reverify(tmp_path, monkeypatch, run_key):
    ask, staged = "ask-20261203T161019-08a3dc", "warp-2026-12-03-resumed-08a3dc"
    run_dir = tmp_path / "state" / "warp" / staged
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text("{}", encoding="utf-8")
    (run_dir / "run.json").write_text(json.dumps({"resumed_from": ask}), encoding="utf-8")
    (tmp_path / "test_x.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    inventory = {"inventories": [{"edited": ["module.py"], "owned": ["test_x.py"]}]}
    monkeypatch.setattr(headless, "_invoke_source", lambda *_a: inventory)
    monkeypatch.setattr(headless, "_check_run_base", lambda *_a: None)
    monkeypatch.setattr(headless, "_record_measured_rev", lambda *_a: ("a" * 40, None))
    monkeypatch.setattr(headless, "_run_pinned_test_leg", lambda *_a, **_k: (0, {
        "tests_run": 1, "status_after": "pass", "own_tree": {"at": "a" * 40}}))
    return headless._reverify_test_leg(
        {"run_key": run_key, "slice_prefixes": ["prep"], "base": "b" * 40, "verify_scope_targets": {}},
        str(tmp_path), tmp_path / "ops", 30, run_id=staged,
    ), ask, staged


def test_reverify_accepts_the_inventory_run_key_of_a_resume_ancestor(tmp_path, monkeypatch):
    for key in ("ask-20261203T161019-08a3dc", "warp-2026-12-03-resumed-08a3dc"):
        result, _, _ = _lineage_reverify(tmp_path, monkeypatch, key)
        assert result["tests_run"] == 1 and result["status_before"] == "pass", result


def test_reverify_still_refuses_a_run_key_outside_the_resume_lineage(tmp_path, monkeypatch):
    result, _, _ = _lineage_reverify(tmp_path, monkeypatch, "ask-20261203T000000-ffffff")
    assert result["tests_run"] == 0
    assert "review inventory belongs to a different run" in result["reverify_error"]


def test_a_findings_record_stamped_with_the_ancestor_id_is_a_stored_reply_of_the_resumed_run(tmp_path):
    from coordinator_core.ops import review_prep

    ask, staged = "ask-20261203T161019-08a3dc", "warp-2026-12-03-resumed-08a3dc"
    run_dir = tmp_path / "state" / "warp" / staged
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({"resumed_from": ask}), encoding="utf-8")
    assert review_prep.run_lineage(tmp_path, staged) == {staged, ask}
    assert review_prep.run_lineage(tmp_path, ask) == {staged, ask}


def test_run_lineage_keeps_an_unrelated_run_outside_both_directions(tmp_path):
    from coordinator_core.ops import review_prep

    ask, staged = "ask-20261203T161019-08a3dc", "warp-2026-12-03-resumed-08a3dc"
    other_ask, other_warp = "ask-20261203T170000-ffffff", "warp-2026-12-03-other-ffffff-20261203T170100-abcdef"
    for rid, link in ((staged, ask), (other_warp, None), (ask, None), (other_ask, None)):
        run_dir = tmp_path / "state" / "warp" / rid
        run_dir.mkdir(parents=True)
        (run_dir / "run.json").write_text(json.dumps({"resumed_from": link} if link else {}), encoding="utf-8")
    assert review_prep.run_lineage(tmp_path, ask) == {ask, staged}
    assert review_prep.run_lineage(tmp_path, staged) == {ask, staged}
    assert review_prep.run_lineage(tmp_path, other_ask) == {other_ask}
    assert review_prep.run_lineage(tmp_path, other_warp) == {other_warp}


def test_reverify_for_the_ask_id_accepts_an_inventory_keyed_by_the_expanded_warp(tmp_path, monkeypatch):
    ask, staged = "ask-20261203T161019-08a3dc", "warp-2026-12-03-resumed-08a3dc"
    for rid, doc in ((staged, {"resumed_from": ask}), (ask, {})):
        run_dir = tmp_path / "state" / "warp" / rid
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "manifest.json").write_text("{}", encoding="utf-8")
        (run_dir / "run.json").write_text(json.dumps(doc), encoding="utf-8")
    (tmp_path / "test_x.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    inventory = {"inventories": [{"edited": ["module.py"], "owned": ["test_x.py"]}]}
    monkeypatch.setattr(headless, "_invoke_source", lambda *_a: inventory)
    monkeypatch.setattr(headless, "_check_run_base", lambda *_a: None)
    monkeypatch.setattr(headless, "_record_measured_rev", lambda *_a: ("a" * 40, None))
    monkeypatch.setattr(headless, "_run_pinned_test_leg", lambda *_a, **_k: (0, {
        "tests_run": 1, "status_after": "pass", "own_tree": {"at": "a" * 40}}))
    result = headless._reverify_test_leg(
        {"run_key": staged, "slice_prefixes": ["prep"], "base": "b" * 40, "verify_scope_targets": {}},
        str(tmp_path), tmp_path / "ops", 30, run_id=ask,
    )
    assert result["tests_run"] == 1, result


def _freeze_sidecar(tmp_path, staged, base, stamped):
    from pathlib import Path

    import yaml

    from coordinator_core.ops.review_slice_id import run_prep_slice_prefix
    from coordinator_core.session.machinery_paths import share_dir

    share = Path(share_dir(str(tmp_path), "sess-lineage"))
    share.mkdir(parents=True, exist_ok=True)
    fm = {k: None for k in ("plan_id", "share_dir", "verdict", "basis", "whole_diff_path", "product_files",
                            "foreign_claims", "slices", "whole_diff_sidecars", "sidecar_path", "excluded",
                            "review_skip")}
    fm.update(agent_type="engine:prep-freeze", run_base_sha=base, run_id=stamped, paths=[])
    (share / f"{run_prep_slice_prefix(staged, base)}.review-prep.md").write_text(
        "---\n" + yaml.safe_dump(fm) + "---\n", encoding="utf-8")


def test_stored_reply_for_run_follows_the_resume_lineage_and_refuses_an_unrelated_stamp(tmp_path):
    from coordinator_core.ops import review_prep

    ask, staged, base = "ask-20261203T161019-08a3dc", "warp-2026-12-03-resumed-08a3dc", "b" * 40
    run_dir = tmp_path / "state" / "warp" / staged
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({"resumed_from": ask}), encoding="utf-8")
    _freeze_sidecar(tmp_path, staged, base, ask)
    got = review_prep.stored_reply_for_run(tmp_path, "sess-lineage", base, run_key=staged)
    assert got is not None and got["run_base_sha"] == base
    _freeze_sidecar(tmp_path, staged, base, "ask-20261203T000000-ffffff")
    assert review_prep.stored_reply_for_run(tmp_path, "sess-lineage", base, run_key=staged) is None


@pytest.mark.parametrize("failing,expected_status,expected_failing", [
    (["test_x.py::test_a"], "pass", []),
    (["test_x.py::test_a", "test_x.py::test_b"], "fail", ["test_x.py::test_a", "test_x.py::test_b"]),
])
def test_reverify_clears_failing_only_when_all_failing_are_pre_existing(
    tmp_path, monkeypatch, failing, expected_status, expected_failing,
):
    (tmp_path / "test_x.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(headless, "_invoke_source", lambda *_a: {
        "inventories": [{"edited": ["module.py"], "owned": ["test_x.py"]}],
    })
    detail = [{"node_id": nid, "message": "boom"} for nid in failing]
    monkeypatch.setattr(headless, "_run_pinned_test_leg", lambda *_a, **_k: (0, {
        "tests_run": 2,
        "status_after": "fail",
        "failing": list(failing),
        "failing_detail": detail,
        "pre_existing": ["test_x.py::test_a"],
    }))
    result = headless._reverify_test_leg(
        {"run_key": "run", "slice_prefixes": ["prep"], "base": "b" * 40, "verify_scope_targets": {}},
        str(tmp_path), tmp_path / "ops", 30,
    )
    assert result["status_before"] == expected_status
    assert result["failing"] == expected_failing
    assert result["failing_detail"] == ([] if not expected_failing else detail)
    assert result["pre_existing"] == ["test_x.py::test_a"]


def _two_run_inventories(repo, base):
    from coordinator_core.ops.review_slice_id import run_prep_slice_prefix

    (repo / "test_reviewed.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    own = {"edited": ["module.py", "test_reviewed.py"], "created": [], "owned": ["test_reviewed.py"],
           "tripwires": [], "tripwires_not_selected": [], "error": None,
           "run_key": "run-a", "slice_prefix": run_prep_slice_prefix("run-a", base)}
    foreign = {"edited": [], "created": [], "owned": [], "tripwires": [], "tripwires_not_selected": [],
               "error": None, "run_key": "run-b", "slice_prefix": run_prep_slice_prefix("run-b", base)}
    return own, foreign


def test_host_reverify_refuses_another_runs_inventory_by_name(tmp_path, monkeypatch):
    base = "a" * 40
    own, foreign = _two_run_inventories(tmp_path, base)
    ran = []

    def fake(*args, **kwargs):
        ran.append(args[3])
        return 0, {"status": "pass", "status_after": "pass", "tests_run": 1}

    monkeypatch.setattr(headless, "_run_pinned_test_leg", fake)
    params = {"base": base, "slice_prefixes": ["p0", "p1"], "run_key": "run-a"}
    for inventories in ([foreign], [own, foreign], [foreign, own]):
        monkeypatch.setattr(headless, "_invoke_source", lambda *_a, inv=inventories: {"inventories": inv})
        with pytest.raises(ValueError, match="run-b"):
            headless._reverify_test_leg(params, str(tmp_path), tmp_path / "ops", 30)
    assert ran == []

    monkeypatch.setattr(headless, "_invoke_source", lambda *_a: {"inventories": [own]})
    result = headless._reverify_test_leg(params, str(tmp_path), tmp_path / "ops", 30)
    assert result["tests_run"] == 1 and result["status_before"] == "pass"
    assert ran == [["test_reviewed.py"]]


def test_host_reverify_refuses_a_foreign_slice_prefix_even_without_a_run_key_stamp(tmp_path, monkeypatch):
    base = "a" * 40
    own, foreign = _two_run_inventories(tmp_path, base)
    foreign.pop("run_key")
    monkeypatch.setattr(headless, "_invoke_source", lambda *_a: {"inventories": [foreign]})
    with pytest.raises(ValueError, match="run-b"):
        headless._reverify_test_leg(
            {"base": base, "slice_prefixes": ["p0"], "run_key": "run-a"}, str(tmp_path), tmp_path / "ops", 30,
        )


def test_review_reverify_batch_stamps_each_inventory_with_the_run_it_was_asked_for(tmp_path):
    from coordinator_core.ops import review_reverify
    from coordinator_core.ops.review_slice_id import run_prep_slice_prefix

    base = "a" * 40
    foreign_prefix = run_prep_slice_prefix("run-b", base)
    reply = review_reverify._handler(
        {"base": base, "slice_prefixes": [foreign_prefix, "p1"], "session_id": "s", "run_key": "run-a"}, tmp_path,
    )
    assert [r["run_key"] for r in reply["inventories"]] == ["run-a", "run-a"]
    assert reply["inventories"][0]["slice_prefix"] == run_prep_slice_prefix("run-a", base)
    assert review_reverify.prefix_belongs_to_run(run_prep_slice_prefix("run-a", base), "run-a", base)
    assert not review_reverify.prefix_belongs_to_run(foreign_prefix, "run-a", base)


def test_an_empty_inventory_falls_back_to_the_manifests_declared_test_targets(tmp_path, monkeypatch):
    """Example-Game-Repo 37933f: a nested project's tests (tools/x/tests) are in no inventory; the manifest declares them."""
    from coordinator_core.session.record_homes import home_dir

    repo = tmp_path / "product"
    (repo / "tools" / "x" / "tests").mkdir(parents=True)
    (repo / "tools" / "x" / "tests" / "test_wrap.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    run_dir = Path(home_dir(str(repo), "warp")) / "run"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(json.dumps({"test_targets": ["tools/x/tests/test_wrap.py"]}), encoding="utf-8")
    monkeypatch.setattr(headless, "_invoke_source", lambda *_args: {"inventories": [{
        "edited": ["tools/x/wrap.py"], "created": [], "owned": [], "tripwires": [],
        "tripwires_not_selected": [], "error": None,
    }], "error": None})
    seen = []

    def _leg(_root, _out, _artifacts, selected, *_rest):
        seen.extend(selected)
        return 0, {"tests_run": len(selected), "status": "pass", "status_after": "pass"}

    monkeypatch.setattr(headless, "_run_pinned_test_leg", _leg)
    receipt = headless._reverify_test_leg(
        {"base": "a" * 40, "slice_prefixes": ["prep"], "run_key": "run"}, str(repo), tmp_path / "operations", 30)
    assert seen == ["tools/x/tests/test_wrap.py"]
    assert "no runnable Python test target" not in str((receipt or {}).get("reverify_error"))
