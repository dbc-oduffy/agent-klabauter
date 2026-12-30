"""The commands a `review-stamp mint` refusal prints, run as printed, end in a recorded verdict and a mint."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

from coordinator_core.ops import review_stamp as m
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import cli
from coordinator_core.ops.dispatch_emit import reverify_delivery as rd
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_FLAGS = no_console_creationflags()
_PLAN_ID = "pln-printedroute-abc123"
_PLAN_REL = "docs/plans/example.md"
_RUN_REL = ".coordinator-local/subagent-share/s1/run-record.md"
_PASS = {"status": "pass", "run": 3, "failed": 0, "sidecar": ".coordinator-local/subagent-share/s1/tests.md"}
_TESTS_SIDECAR = "---\nagent_type: coordinator:test-runner\nstatus: complete\n---\nbody\n"
_JUDGE = {"status": "met", "observation": "held at HEAD"}
_RUNNER = """
const fs = require('fs');
const [scriptPath, reply] = process.argv.slice(1);
const src = fs.readFileSync(scriptPath, 'utf8').replace(/^export const meta/m, 'const meta');
const calls = [];
const agent = async (prompt, opts) => { calls.push(opts.phase || opts.label); return JSON.parse(reply); };
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
new AsyncFunction('args', 'agent', 'parallel', 'pipeline', 'phase', 'workflow', src)(
  {}, agent, async (xs) => Promise.all(xs.map((f) => f())), async () => ({}), () => {}, async () => ({})
).then((result) => console.log(JSON.stringify({ calls, result })))
 .catch((e) => { console.error(String((e && e.stack) || e)); process.exit(1); });
"""


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, **_FLAGS
    ).stdout.strip()


def _repo(tmp_path: Path, **overrides) -> Path:
    repo = tmp_path / "repo"
    (repo / "docs" / "plans").mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / _PLAN_REL).write_text(
        textwrap.dedent(
            f"""\
            ---
            title: Example
            created: 2026-10-16
            author: test
            status: executing
            plan_id: {_PLAN_ID}
            prime_exit_criterion:
              statement: a.txt holds x
            scope:
              - {_PLAN_REL}
            ---

            # Example
            """
        ),
        encoding="utf-8",
    )
    (repo / "a.txt").write_text("x\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".coordinator-local/\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "work\n\nInline-Review: applies run-record")
    head = _git(repo, "rev-parse", "HEAD")
    run = {
        "plan_id": _PLAN_ID,
        "recorded_at": "2026-10-16T10:00:00+00:00",
        "prep": {"run_base_sha": head, "product_files": 1, "foreign_claims": [], "slice_files": ["a.txt"]},
        "delivery": None,
        "delivery_not_run": "returned no result",
        "tests": _PASS,
        "criterion": {"status": "met", "observation": "held", "sidecar": None},
        "slices": 1,
    }
    run.update(overrides)
    record = repo / _RUN_REL
    record.parent.mkdir(parents=True)
    record.write_text(
        "---\n" + "\n".join(f"{k}: {json.dumps(v)}" for k, v in run.items()) + "\n---\n\nbody\n",
        encoding="utf-8",
    )
    (record.parent / "tests.md").write_text(_TESTS_SIDECAR, encoding="utf-8")
    return repo


def _printed(refusal: str, program: str) -> list[str]:
    found = re.findall(rf"`({program} [^`]*)`", refusal)
    assert len(found) == 1, refusal
    return shlex.split(found[0])[1:]


def _emit_and_run(repo: Path, capsys: pytest.CaptureFixture[str], reply: dict) -> tuple[list[str], dict, str]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    assert m.main(["mint", "--plan", _PLAN_REL, "--repo-root", str(repo)]) == 1
    refusal = capsys.readouterr().err
    emit_argv = _printed(refusal, "emit-dispatch-workflow")
    assert cli.main(emit_argv) == 0, capsys.readouterr().err
    capsys.readouterr()
    out = emit_argv[emit_argv.index("--out") + 1]
    proc = subprocess.run(
        [node, "-e", _RUNNER, str(repo / out), json.dumps(reply)],
        capture_output=True, text=True, encoding="utf-8", timeout=60, **_FLAGS,
    )
    assert proc.returncode == 0, proc.stderr
    ran = json.loads(proc.stdout.strip().splitlines()[-1])
    return ran["calls"], ran["result"], refusal


def _record_printed(refusal: str, result: dict) -> int:
    argv = _printed(refusal, "reverify-delivery")
    return rd.main([json.dumps(result) if a == "<task" else a for a in argv if a != "output>"])


def test_the_printed_commands_record_a_verdict_and_mint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo)
    calls, result, refusal = _emit_and_run(repo, capsys, _JUDGE)

    assert len(calls) == 1, calls
    assert result["tests"] == {
        **_PASS, "baseline_method": None, "baseline": None, "skipped": None, "carried_from": "run-record",
    }
    assert _record_printed(refusal, result) == 0, capsys.readouterr().err
    written = rd._frontmatter(repo / capsys.readouterr().out.strip())
    assert written["tests"]["carried_from"] == "run-record"
    assert written["delivery"] == {"verdict": None, "unbacked": [], "exempt": True}
    assert (repo / _PASS["sidecar"]).read_text(encoding="utf-8") == _TESTS_SIDECAR

    assert m.main(["mint", "--plan", _PLAN_REL, "--repo-root", str(repo)]) == 0, capsys.readouterr().err


@pytest.mark.parametrize("tests", [None, {"status": "not_run"}, {"status": "fail", "run": 1, "failed": 1}])
def test_without_passing_tests_the_script_runs_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, tests) -> None:
    repo = _repo(tmp_path, tests=tests or {})
    monkeypatch.chdir(repo)
    out = repo / "p.workflow.mjs"
    rd.emit_reverify(repo_root=repo, plan_path=str(repo / _PLAN_REL), run_record=_RUN_REL, out_path=str(out))
    text = out.read_text(encoding="utf-8")
    assert "tests_run" in text and "carried_from" not in text


def test_passing_tests_with_skips_record_and_mint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    repo = _repo(tmp_path, tests={**_PASS, "status": "pass-with-skips"})
    monkeypatch.chdir(repo)
    _, result, refusal = _emit_and_run(repo, capsys, _JUDGE)
    assert _record_printed(refusal, result) == 0, capsys.readouterr().err
    written = rd._frontmatter(repo / capsys.readouterr().out.strip())
    assert written["tests"]["status"] == "pass" and written["tests"]["skipped"] is True
    assert m.main(["mint", "--plan", _PLAN_REL, "--repo-root", str(repo)]) == 0, capsys.readouterr().err


@pytest.mark.parametrize("judge", [{"status": "not_met", "observation": "no"}, {"status": "met", "observation": ""}])
def test_an_unmet_or_unobserved_criterion_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, judge
) -> None:
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo)
    _, result, refusal = _emit_and_run(repo, capsys, judge)
    _record_printed(refusal, result)
    assert m.main(["mint", "--plan", _PLAN_REL, "--repo-root", str(repo)]) == 1


def test_claims_the_run_listed_unbacked_still_refuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    repo = _repo(tmp_path, delivery={"verdict": None, "claims_unbacked": [{"claim": "c", "anchor": "a"}]})
    monkeypatch.chdir(repo)
    _, result, refusal = _emit_and_run(repo, capsys, _JUDGE)
    assert _record_printed(refusal, result) == 0
    assert m.main(["mint", "--plan", _PLAN_REL, "--repo-root", str(repo)]) == 1


def test_a_stored_prompt_pointer_mints_with_a_passing_build_test(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    pointer = "Read state/warp/r/prompts/p-2e5702be.md in full and follow it as the rest of this brief."
    repo = _repo(tmp_path, delivery_not_run=pointer, tests={"status": "not_run"})
    build_test = repo / ".coordinator-local" / "subagent-share" / "s1" / "build.md"
    build_test.write_text("---\nstatus: pass\nrun: 3\nfailed: 0\n---\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    argv = ["mint", "--plan", _PLAN_REL, "--repo-root", str(repo), "--build-test", str(build_test)]
    assert m.main(argv) == 0, capsys.readouterr().err
