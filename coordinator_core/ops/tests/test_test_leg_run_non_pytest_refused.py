"""A declared vitest spec (a sizing `test_targets:` entry) runs through the declared JS/TS runner, or is refused
typed `test-runner-undeclared` when the repo declares none."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops import js_test_runner as jtr
from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.tests.test_test_leg_run import PIN, repo  # noqa: F401  (pytest fixture)

SPEC = "control/server/src/headless/cli-severity.test.ts"
VITEST_PASS = " Test Files  1 passed (1)\n      Tests  3 passed (3)\n"


def _run(out: Path) -> tuple[int, dict]:
    code = tlr.main(["--out", str(out), "--", SPEC])
    return code, json.loads(out.read_text(encoding="utf-8"))


def _write_spec(repo: Path) -> None:
    spec = repo / SPEC
    spec.parent.mkdir(parents=True)
    spec.write_text("// spec\n", encoding="utf-8")


def test_a_declared_runner_is_invoked_with_the_vitest_target(repo, tmp_path, monkeypatch):  # noqa: F811
    _write_spec(repo)
    (repo / "coordinator.local.md").write_text(f'{PIN[:-4]}fast_test_cmd: "pnpm vitest run"\n---\n', encoding="utf-8")
    calls: list[tuple] = []

    def fake(argv, targets, cwd, budget_s):
        calls.append((list(argv), list(targets)))
        return {"rc": 0, "stdout": VITEST_PASS, "stderr": "", "argv": [*argv, "--", *targets]}

    monkeypatch.setattr(jtr, "run", fake)
    code, data = _run(tmp_path / "o.json")
    assert code == 0
    assert calls == [(["pnpm", "vitest", "run"], [SPEC])]
    assert data["tests_run"] == 3 and data["status_after"] == "pass"
    assert tlr.ltt.ZERO_RUN_CAUSE_KEY not in data


def test_no_declared_runner_refuses_typed_test_runner_undeclared(repo, tmp_path, monkeypatch):  # noqa: F811
    _write_spec(repo)
    calls: list = []
    monkeypatch.setattr(jtr, "run", lambda *a, **k: calls.append(a))
    _, data = _run(tmp_path / "o.json")
    assert calls == []
    assert data[tlr.ltt.ZERO_RUN_CAUSE_KEY] == jtr.ZERO_RUN_UNDECLARED == "test-runner-undeclared"
    assert data["status_after"] != "pass" and data["tests_run"] == 0
