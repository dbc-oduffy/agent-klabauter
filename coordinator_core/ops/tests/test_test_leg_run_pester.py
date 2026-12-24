"""`_pester_leg` / `_run_with_pester` run `.Tests.ps1` targets through the Pester runner in place, group them by
owning directory root, type infra, honour declared targets and settle baseline-red; the runner is injected."""

from __future__ import annotations

import subprocess
from pathlib import Path

from coordinator_core.ops import pester_test_runner as ptr
from coordinator_core.testing import git_setup
from coordinator_core.ops import test_leg_run as tlr

PASS = "PESTER_SUMMARY total=2 passed=2 failed=0\n"


def _red(*ids: str, total: int = 3) -> str:
    lines = "".join(f"PESTER_FAIL {i}\n" for i in ids)
    return f"PESTER_SUMMARY total={total} passed={total - len(ids)} failed={len(ids)}\n{lines}"


def _result() -> dict:
    return {"failing": [], "failing_detail": [], "tests_run": 0, "tests_failed": 0, "status_after": "pass",
            "pre_existing": []}


def _inject(monkeypatch, *, rc: int = 0, stdout: str = PASS, **extra) -> list[tuple]:
    calls: list[tuple] = []

    def fake(root, rel_targets, budget_s):
        calls.append((Path(root), list(rel_targets)))
        return {"rc": rc, "stdout": stdout, "stderr": "", "argv": ["pwsh", *rel_targets], **extra}

    monkeypatch.setattr(ptr, "run", fake)
    return calls


def _spec(repo: Path, rel: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("Describe 'a' { It 'b' { $true | Should -BeTrue } }\n", encoding="utf-8")


def _kwargs(cwd: Path) -> dict:
    return dict(base_sha=None, head_sha=None, base_export_out=None, budget_s=60.0, cwd=str(cwd))


def test_a_pester_target_runs_in_place_and_never_reaches_pytest(tmp_path, monkeypatch):
    _spec(tmp_path, "t/A.Tests.ps1")
    calls = _inject(monkeypatch)
    monkeypatch.setattr(tlr, "_run_once", lambda *a, **k: (_ for _ in ()).throw(AssertionError("pytest path")))
    result = tlr._run_retrying(["t/A.Tests.ps1"], **_kwargs(tmp_path))
    assert calls == [(tmp_path.resolve(), ["t/A.Tests.ps1"])]
    assert result["status_after"] == "pass" and result["tests_run"] == 2
    assert result["pester_runner"]["in_place"] is True and result["pester_runner"]["argv"] == ["pwsh", "t/A.Tests.ps1"]
    assert "pester_pass" not in result and tlr.ltt.ZERO_RUN_CAUSE_KEY not in result


def test_a_red_pester_target_fails_the_leg_with_its_ids(tmp_path, monkeypatch):
    _spec(tmp_path, "A.Tests.ps1")
    _inject(monkeypatch, rc=1, stdout=_red("A.Tests.ps1::d i"))
    result = tlr._run_retrying(["A.Tests.ps1"], **_kwargs(tmp_path))
    assert result["status_after"] == "fail" and result["failing"] == ["A.Tests.ps1::d i"]
    assert result["tests_run"] == 3 and result["tests_failed"] == 1


def test_targets_group_by_owning_directory_root_one_invocation_each(tmp_path, monkeypatch):
    (tmp_path / "mod1" / ".git").mkdir(parents=True)
    _spec(tmp_path, "mod1/tests/A.Tests.ps1")
    _spec(tmp_path, "mod1/B.Tests.ps1")
    _spec(tmp_path, "loose/C.Tests.ps1")
    calls = _inject(monkeypatch, stdout=_red("tests/A.Tests.ps1::d i", total=2))
    result = _result()
    tlr._pester_leg(result, ["mod1/tests/A.Tests.ps1", "mod1/B.Tests.ps1", "loose/C.Tests.ps1"],
                    str(tmp_path), 60.0, ())
    by_root = {root: targets for root, targets in calls}
    assert len(calls) == 2
    assert by_root[(tmp_path / "mod1").resolve()] == ["tests/A.Tests.ps1", "B.Tests.ps1"]
    assert by_root[tmp_path.resolve()] == ["loose/C.Tests.ps1"]
    assert "mod1/tests/A.Tests.ps1::d i" in result["failing"]


def test_runner_infra_with_zero_tests_is_test_infra_failure_never_green(tmp_path, monkeypatch):
    _spec(tmp_path, "A.Tests.ps1")
    _inject(monkeypatch, rc=127, stdout="", infra="pwsh not found on PATH: Pester 5 needs PowerShell 7")
    result = _result()
    tlr._pester_leg(result, ["A.Tests.ps1"], str(tmp_path), 60.0, ())
    assert result[tlr.ltt.ZERO_RUN_CAUSE_KEY] == "test_infra_failure" and "pwsh not found" in result["summary"]
    assert result["pester_pass"] is False and result["tests_run"] == 0
    assert result["failing_detail"][-1]["node_id"] == "pester_runner"


def test_pester_5_missing_marker_in_output_is_infra(tmp_path, monkeypatch):
    _spec(tmp_path, "A.Tests.ps1")
    _inject(monkeypatch, rc=3, stdout="PESTER_INFRA: Pester 5 is not importable: nope\n")
    result = _result()
    tlr._pester_leg(result, ["A.Tests.ps1"], str(tmp_path), 60.0, ())
    assert result[tlr.ltt.ZERO_RUN_CAUSE_KEY] == "test_infra_failure" and result["pester_pass"] is False


def test_a_missing_pester_target_is_typed_not_run(tmp_path, monkeypatch):
    calls = _inject(monkeypatch)
    result = _result()
    tlr._pester_leg(result, ["gone/A.Tests.ps1"], str(tmp_path), 60.0, ())
    assert calls == [] and result["missing_targets"] == ["gone/A.Tests.ps1"] and result["pester_pass"] is False
    assert result[tlr.ltt.ZERO_RUN_CAUSE_KEY] == tlr.ltt.ZERO_RUN_SELECTED_TEST_MISSING


def test_a_declared_pester_target_survives_reselection_into_the_pester_split(tmp_path, monkeypatch):
    _spec(tmp_path, "t/A.Tests.ps1")
    calls = _inject(monkeypatch)
    monkeypatch.setattr(tlr, "_leg_declared_targets", lambda cwd, run_id: ["t/A.Tests.ps1"])
    result = tlr.run([], run_id="r1", touched=(), **_kwargs(tmp_path))
    assert calls == [(tmp_path.resolve(), ["t/A.Tests.ps1"])]
    assert result[tlr.RESELECTED_KEY] == ["t/A.Tests.ps1"] and result["tests_run"] == 2
    assert result["status_after"] == "pass"


def test_pester_and_python_halves_sum_and_both_must_pass(tmp_path, monkeypatch):
    _spec(tmp_path, "A.Tests.ps1")
    _inject(monkeypatch)
    py = _result() | {"tests_run": 5, "status": "pass"}
    monkeypatch.setattr(tlr, "run", lambda targets, **k: dict(py))
    result = tlr._run_with_pester(["A.Tests.ps1"], ["tests/test_x.py"], budget_s=60.0, cwd=str(tmp_path), touched=())
    assert result["tests_run"] == 7 and result["status_after"] == "pass"
    py["status_after"] = "fail"
    again = tlr._run_with_pester(["A.Tests.ps1"], ["tests/test_x.py"], budget_s=60.0, cwd=str(tmp_path), touched=())
    assert again["status_after"] == "fail"


def _git_repo(repo: Path) -> str:
    def git(*args: str) -> str:
        return git_setup.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=repo,
                              capture_output=True, text=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()

    git("init", "-q")
    git("add", "--", "a", "b")
    git("commit", "-q", "-m", "base")
    return git("rev-parse", "HEAD")


def _baseline_fixture(repo: Path) -> str:
    _spec(repo, "a/A.Tests.ps1")
    _spec(repo, "b/B.Tests.ps1")
    return _git_repo(repo)


def _fake_with_base(monkeypatch, repo: Path, red_at_base: set[str]) -> list[tuple]:
    calls: list[tuple] = []

    def fake(root, rel_targets, budget_s):
        root = Path(root)
        calls.append((root, list(rel_targets)))
        at_base = root.resolve() != repo.resolve()
        failing = [t + "::d i" for t in rel_targets if not at_base or t in red_at_base]
        return {"rc": 1 if failing else 0, "stdout": _red(*failing, total=2) if failing else PASS, "stderr": "",
                "argv": ["pwsh"]}

    monkeypatch.setattr(ptr, "run", fake)
    return calls


def test_baseline_red_in_an_untouched_spec_is_pre_existing_and_a_touched_one_is_new_red(tmp_path, monkeypatch):
    base = _baseline_fixture(tmp_path)
    calls = _fake_with_base(monkeypatch, tmp_path, red_at_base={"a/A.Tests.ps1"})
    result = _result()
    tlr._pester_leg(result, ["a/A.Tests.ps1", "b/B.Tests.ps1"], str(tmp_path), 60.0, ["b/B.Tests.ps1"], base)
    assert result["pre_existing"] == ["a/A.Tests.ps1::d i"]
    assert result["new_red"] == ["b/B.Tests.ps1::d i"]
    assert result["pester_pass"] is False
    base_calls = [c for c in calls if c[0].resolve() != tmp_path.resolve()]
    assert [c[1] for c in base_calls] == [["a/A.Tests.ps1"]]


def test_a_red_that_passes_at_base_is_new_red(tmp_path, monkeypatch):
    base = _baseline_fixture(tmp_path)
    _fake_with_base(monkeypatch, tmp_path, red_at_base=set())
    result = _result()
    tlr._pester_leg(result, ["a/A.Tests.ps1"], str(tmp_path), 60.0, [], base)
    assert result["pre_existing"] == [] and result["new_red"] == ["a/A.Tests.ps1::d i"]


def test_only_baseline_reds_leave_the_pester_half_green(tmp_path, monkeypatch):
    base = _baseline_fixture(tmp_path)
    _fake_with_base(monkeypatch, tmp_path, red_at_base={"a/A.Tests.ps1"})
    result = _result()
    tlr._pester_leg(result, ["a/A.Tests.ps1"], str(tmp_path), 60.0, [], base)
    assert result["pre_existing"] == ["a/A.Tests.ps1::d i"] and result["new_red"] == []
    assert result["pester_pass"] is True


def test_an_unmeasurable_base_excuses_nothing(tmp_path, monkeypatch):
    _baseline_fixture(tmp_path)
    _fake_with_base(monkeypatch, tmp_path, red_at_base={"a/A.Tests.ps1"})
    result = _result()
    tlr._pester_leg(result, ["a/A.Tests.ps1"], str(tmp_path), 60.0, [], "0" * 40)
    assert result["pre_existing"] == [] and result["new_red"] == ["a/A.Tests.ps1::d i"]
    assert result["pester_runner"]["unverified_at_base"] == ["a/A.Tests.ps1::d i"]
    assert result["pester_pass"] is False
