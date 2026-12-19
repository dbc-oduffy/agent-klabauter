"""`_js_leg` runs each JS target from its nearest vitest-declaring package root and types a zero-test load failure
as `test_infra_failure` naming the runner and the load error; the runner is injected, nothing spawns."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops import js_test_runner as jtr
from coordinator_core.ops import test_leg_run as tlr

VITEST_PASS = " Test Files  1 passed (1)\n      Tests  35 passed (35)\n"
STRIP_ONLY_ERROR = (
    "SyntaxError [ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX]: TypeScript parameter property is not supported in "
    "strip-only mode (file failed to load; zero tests in it ran)\n"
)
TARGET = "control/server/src/x.test.ts"


def _fixture(repo: Path, *, vitest: bool) -> None:
    pkg = repo / "control" / "server"
    (pkg / "src").mkdir(parents=True)
    deps = {"devDependencies": {"vitest": "^1.0.0"}} if vitest else {}
    (pkg / "package.json").write_text(json.dumps({"name": "server", **deps}), encoding="utf-8")
    (pkg / "src" / "x.test.ts").write_text("export class A { constructor(private x: number) {} }\n", encoding="utf-8")
    (repo / "package.json").write_text(json.dumps({"scripts": {"test": "node --test"}}), encoding="utf-8")


def _result() -> dict:
    return {"failing": [], "failing_detail": [], "tests_run": 0, "tests_failed": 0, "status_after": "pass"}


def _inject(monkeypatch, *, rc: int, stdout: str, stderr: str = "") -> list[tuple]:
    calls: list[tuple] = []

    def fake(argv, targets, cwd, budget_s):
        calls.append((list(argv), list(targets), str(cwd)))
        return {"rc": rc, "stdout": stdout, "stderr": stderr, "argv": [*argv, *targets]}

    monkeypatch.setattr(jtr, "run", fake)
    return calls


def test_a_ts_target_under_a_vitest_package_runs_vitest_from_the_package_root(tmp_path, monkeypatch):
    _fixture(tmp_path, vitest=True)
    calls = _inject(monkeypatch, rc=0, stdout=VITEST_PASS)
    result = _result()
    tlr._js_leg(result, [TARGET], str(tmp_path), 60.0, ())
    argv, targets, cwd = calls[0]
    assert len(calls) == 1 and "vitest" in argv and targets == ["src/x.test.ts"]
    assert Path(cwd) == (tmp_path / "control" / "server").resolve()
    assert result["js_runner"]["kind"] == "vitest" and result["tests_run"] == 35 and result["js_pass"] is True
    assert tlr.ltt.ZERO_RUN_CAUSE_KEY not in result


def test_a_ts_target_under_a_package_declaring_no_runner_keeps_the_repo_level_runner(tmp_path, monkeypatch):
    _fixture(tmp_path, vitest=False)
    calls = _inject(monkeypatch, rc=0, stdout="ok\n")
    result = _result()
    tlr._js_leg(result, [TARGET], str(tmp_path), 60.0, ())
    assert len(calls) == 1 and calls[0][1] == [TARGET] and Path(calls[0][2]) == tmp_path
    assert "vitest" not in calls[0][0]


def test_a_zero_test_load_failure_is_test_infra_failure_naming_runner_and_error(tmp_path, monkeypatch):
    _fixture(tmp_path, vitest=True)
    _inject(monkeypatch, rc=1, stdout="", stderr=STRIP_ONLY_ERROR)
    result = _result()
    tlr._js_leg(result, [TARGET], str(tmp_path), 60.0, ())
    assert result[tlr.ltt.ZERO_RUN_CAUSE_KEY] == "test_infra_failure"
    for text in (result["summary"], result["failing_detail"][-1]["message"]):
        assert "vitest" in text and "ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX" in text
    assert result["js_pass"] is False and result["tests_run"] == 0
    assert "review_blocked" not in json.dumps(result)


def test_a_real_red_with_tests_run_is_not_reclassified_as_infra(tmp_path, monkeypatch):
    _fixture(tmp_path, vitest=True)
    out = " Test Files  1 failed (1)\n      Tests  1 failed | 2 passed (3)\n FAIL  src/x.test.ts > a > b\n"
    _inject(monkeypatch, rc=1, stdout=out)
    result = _result()
    tlr._js_leg(result, [TARGET], str(tmp_path), 60.0, ())
    assert tlr.ltt.ZERO_RUN_CAUSE_KEY not in result and result["js_pass"] is False
    assert result["tests_run"] == 3


def test_targets_in_two_vitest_packages_run_once_per_package_root(tmp_path, monkeypatch):
    _fixture(tmp_path, vitest=True)
    other = tmp_path / "control" / "web"
    (other / "src").mkdir(parents=True)
    (other / "package.json").write_text(json.dumps({"devDependencies": {"vitest": "^1.0.0"}}), encoding="utf-8")
    (other / "src" / "y.test.ts").write_text("// fixture\n", encoding="utf-8")
    calls = _inject(monkeypatch, rc=0, stdout=VITEST_PASS)
    result = _result()
    tlr._js_leg(result, [TARGET, "control/web/src/y.test.ts"], str(tmp_path), 60.0, ())
    assert sorted(Path(c[2]).name for c in calls) == ["server", "web"]
    assert all(c[1] in (["src/x.test.ts"], ["src/y.test.ts"]) for c in calls)
    assert len(result["js_runner"]["groups"]) == 2


def test_a_vitest_package_at_cwd_defers_to_the_repo_level_declaration(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "package.json").write_text(
        json.dumps({"devDependencies": {"vitest": "^1.0.0"}, "scripts": {"test": "vitest run"}}), encoding="utf-8"
    )
    (tmp_path / "src" / "x.test.ts").write_text("// fixture\n", encoding="utf-8")
    calls = _inject(monkeypatch, rc=0, stdout=VITEST_PASS)
    result = _result()
    tlr._js_leg(result, ["src/x.test.ts"], str(tmp_path), 60.0, ())
    expected = jtr.resolve_declared_runner(tmp_path)
    assert len(calls) == 1 and Path(calls[0][2]) == tmp_path and calls[0][1] == ["src/x.test.ts"]
    assert result["js_runner"]["declared_by"] == expected["declared_by"]
    assert len(result["js_runner"]["groups"]) == 1


def test_leg_budget_spent_after_the_first_package_skips_the_next_group(tmp_path, monkeypatch):
    _fixture(tmp_path, vitest=True)
    other = tmp_path / "control" / "web"
    (other / "src").mkdir(parents=True)
    (other / "package.json").write_text(json.dumps({"devDependencies": {"vitest": "^1.0.0"}}), encoding="utf-8")
    (other / "src" / "y.test.ts").write_text("// fixture\n", encoding="utf-8")
    calls: list[str] = []

    def slow(argv, targets, cwd, budget_s):
        calls.append(str(cwd))
        import time

        time.sleep(0.2)
        return {"rc": 0, "stdout": VITEST_PASS, "stderr": "", "argv": [*argv, *targets]}

    monkeypatch.setattr(jtr, "run", slow)
    result = _result()
    tlr._js_leg(result, [TARGET, "control/web/src/y.test.ts"], str(tmp_path), 0.05, ())
    assert len(calls) == 1
    assert result["over_budget"] is True and result["js_pass"] is False
    assert len(result["js_runner"]["groups"]) == 1
