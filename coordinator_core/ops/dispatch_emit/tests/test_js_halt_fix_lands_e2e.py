"""A halt fix that also writes a second ``.test.ts`` file is re-verified and lands; an edit after the re-verify refuses.

Real: vitest, the test leg's command line, the composed review-recovery loop and blocked halt under node, the edit
journal, and ``dispatch.land_run``. Stand-in: the worker behind ``agent()``. Its fix leg writes the files, its re-verify
leg runs the command its prompt carries, on this box.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_remote, test_leg_run
from coordinator_core.ops.dispatch_emit import ask_compose, land_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, RUN_STAGE_FILE
from coordinator_core.ops.dispatch_emit.self_correction import HALT_FIX_LABEL, HALT_REVERIFY_LABEL
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_halt_self_correction as loop
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import repo  # noqa: F401
from coordinator_core.session import core as session_core
from coordinator_core.session import touch_record
from coordinator_core.session_hub_path import session_dir_for
from coordinator_core.testing import node_host
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_MOD, _FIRST, _SECOND = "src/mod.ts", "src/first.test.ts", "src/second.test.ts"
_SIDECAR = "reviewer-sidecar.md"
_UNLOADED = "import './gone'\n"


def _spec(name: str, value: int) -> str:
    """A test file that loads, green when ``value`` is 2."""
    return ("import { test, expect } from 'vitest'\nimport { value } from './mod'\n"
            f"test('{name}', () => {{ expect(value).toBe({value}) }})\n")


_FIRST_GREEN, _SECOND_GREEN = _spec("first", 2), _spec("second", 2)
_SECOND_REWRITTEN = _SECOND_GREEN + "// touched by the fix\n"

_CANNED_AGENT = """const agent = async (prompt, opts) => {
  _calls.push({ label: opts.label, prompt });
  const queue = _script[opts.label] || [];
  const next = queue.shift();
  return next === undefined ? null : next;
};"""
_WORKER_AGENT = """const _lines = require('node:readline').createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const agent = async (prompt, opts) => {
  _calls.push({ label: opts.label });
  console.log(JSON.stringify({ ask: opts.label, prompt }));
  return JSON.parse((await _lines.next()).value);
};"""


@pytest.fixture(params=["", "web/"], ids=["root-package", "nested-package"])
def pkg(request) -> str:
    return request.param


@pytest.fixture
def ts_repo(repo, pkg):  # noqa: F811
    """The run's repository with a vitest package at ``pkg``, over the node_modules ``COORDINATOR_TEST_VITEST_NODE_MODULES`` names."""
    modules = os.environ.get("COORDINATOR_TEST_VITEST_NODE_MODULES", "")
    if not shutil.which("node") or not modules or not (Path(modules) / ".bin" / "vitest").exists():
        pytest.skip("needs node and COORDINATOR_TEST_VITEST_NODE_MODULES naming a node_modules that holds vitest")
    prod._write(repo, ".gitignore", "node_modules\nscratch/\nstate/\n.coordinator-local/\n")
    prod._write(repo, f"{pkg}package.json", json.dumps({"name": "fx", "private": True, "scripts": {"test": "vitest run"}}))
    (repo / pkg / "node_modules").symlink_to(modules, target_is_directory=True)
    prod._git(["add", ".gitignore", f"{pkg}package.json"], repo)
    prod._git(["commit", "-q", "-m", "package"], repo)
    return repo


def _leg(root: Path, out: Path, targets: list) -> dict:
    test_leg_run.main(["--repo-root", str(root), "--run-id", prod.RUN, "--out", str(out), "--", *targets])
    return json.loads(out.read_text(encoding="utf-8"))


def _reviewed_run(root: Path, pkg: str, first: str, second: str) -> None:
    """A run whose review pinned the module and both test files as given."""
    files = [pkg + rel for rel in (_MOD, _FIRST, _SECOND)]
    started = time.time() - 60
    sink = touch_record.sink_path(session_dir_for(root / ".git", prod.SELF))
    for rel, text in zip(files, ("export const value = 2\n", first, second)):
        journaled_write(root, prod.RUN, rel, text)
        touch_record.append_event(
            sink, session_id=prod.SELF, agent_id=None, verb="T", path=rel,
            content_hash=touch_record.compute_content_hash(root / rel), kind="w", timestamp=started + 1,
        )
    prod._declare(root, *files)
    prod._record_dir(root)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started))
    prod._write(root, f"{RECORD_DIR_ROOT}/{prod.RUN}/{RUN_STAGE_FILE}", json.dumps({"started_at": stamp}))
    prod._write(root, f"{RUN_DIR_ROOT}/{prod.RUN}/submission.json", json.dumps({"submitted_at": started}))
    pins = "".join(f"  {p}: '{touch_record.compute_content_hash(root / p)}'\n" for p in files)
    prod._write(root, _SIDECAR, f"---\nverdict: PASS\njudged_sha256:\n{pins}---\n")
    ledger = Path(session_core.sessions_dir(str(root))) / prod.SELF / "dispatched-agents.txt"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(f"fixer\thost\tcoordinator:executor\t{started + 2}\n", encoding="utf-8", newline="\n")


def _worker(root: Path, label: str, prompt: str, fixed: dict) -> dict:
    """The reply of a worker that writes ``fixed`` when asked to fix and runs exactly the tests its prompt names."""
    if label == HALT_FIX_LABEL:
        for rel, text in fixed.items():
            if (root / rel).read_text(encoding="utf-8") != text:
                journaled_write(root, prod.RUN, rel, text)
        return {"status": "DONE", "paths": list(fixed), "reason": "ok", "needs_paths": []}
    assert label == HALT_REVERIFY_LABEL, label
    flags, rest = re.search(r"test_leg_remote (.*?) -- `(.*?)\. Run it ONCE", prompt, re.S).groups()
    out = re.search(r"--out (\S+)", flags).group(1)
    ids, footprint = (json.loads(part) for part in re.findall(r"\[.*?\]", rest))
    targets = list(dict.fromkeys([*ids, *(p for p in footprint if ".test." in p)]))
    argv = ["--repo-root", str(root), "--run-id", prod.RUN, "--out", str(root / out), "--", *targets]
    test_leg_remote.main(argv, chooser=lambda _kind: {"box": None, "local": True, "reason": "test"})
    return {"test": json.loads((root / out).read_text(encoding="utf-8")), "slices": []}


def _recover(root: Path, tmp_path: Path, pkg: str, red: dict, fixed: dict) -> dict:
    """Run the composed loop and halt over ``red``; the second test file is outside the loop's declared paths."""
    assert _CANNED_AGENT in loop._HARNESS
    program = loop._HARNESS.replace(_CANNED_AGENT, _WORKER_AGENT).replace("'r1'", json.dumps(prod.RUN)) % {
        "sizing": json.dumps(loop._SIZING), "arm": json.dumps("s"), "own": json.dumps([pkg + _MOD, pkg + _FIRST])[1:-1],
        "wave": "[]", "reverify": json.dumps(red), "replies": "{}",
        "refire": ask_compose._refire_next_action_helper_js(loop._SIZING),
        "recover": ask_compose._review_recover_js(
            head="H", anchor="A", session_tail="", record_dir=f"{RECORD_DIR_ROOT}/{prod.RUN}",
            run_dir=f"{RUN_DIR_ROOT}/{prod.RUN}", run_id=prod.RUN),
        "halt": ask_compose._review_blocked_halt_js(loop._SIZING),
    }
    script = tmp_path / "loop.cjs"
    script.write_text(program.replace("console.log(JSON.stringify({ halted", "process.stdin.destroy(); console.log(JSON.stringify({ halted"),
                      encoding="utf-8")
    proc = node_host.host().open(
        [shutil.which("node"), str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, encoding="utf-8", **no_console_creationflags())
    try:
        for line in proc.stdout:
            message = json.loads(line)
            if "ask" not in message:
                return message
            proc.stdin.write(json.dumps(_worker(root, message["ask"], message["prompt"], fixed)) + "\n")
            proc.stdin.flush()
        raise AssertionError("the loop ended without a result")
    finally:
        proc.kill()
        proc.wait(30)


def _land(root: Path, reverify: dict) -> dict:
    return prod._land(root, inline_review={**prod.REVIEWED, "wave_sidecar_paths": [_SIDECAR], "reverify": reverify})


def _run(root: Path, tmp_path: Path, pkg: str, *, first: str, second: str, fixed: dict, red_ids: list) -> dict:
    _reviewed_run(root, pkg, first, second)
    red = _leg(root, tmp_path / "red.json", [pkg + _FIRST, pkg + _SECOND])
    assert sorted(red["failing"]) == [pkg + i for i in red_ids], red
    return _recover(root, tmp_path, pkg, red, {pkg + rel: text for rel, text in fixed.items()})


@pytest.mark.parametrize("edited_after", [False, True], ids=["reverified", "edited-after-the-reverify"])
@pytest.mark.parametrize("second", [_UNLOADED, _SECOND_GREEN], ids=["both-red", "second-green"])
def test_a_fix_over_two_test_files_lands_only_as_reverified(ts_repo, tmp_path, pkg, second, edited_after) -> None:
    out = _run(ts_repo, tmp_path, pkg, first=_UNLOADED, second=second,
               fixed={_FIRST: _FIRST_GREEN, _SECOND: _SECOND_REWRITTEN},
               red_ids=[_FIRST, _SECOND] if second == _UNLOADED else [_FIRST])

    assert [c["label"] for c in out["calls"]] == [HALT_FIX_LABEL, HALT_REVERIFY_LABEL], out
    assert out["halted"] is None, out["halted"]
    assert out["reverify"]["status_after"] == "pass" and out["reverify"]["tests_run"] == 2, out["reverify"]
    if edited_after:
        journaled_write(ts_repo, prod.RUN, pkg + _SECOND, _spec("second", 9))

    landed = _land(ts_repo, out["reverify"])

    if edited_after:
        assert landed["committed"] is False and landed["refused"] == land_run.VERDICT_PIN_STALE, landed
        assert landed["paths"] == [pkg + _SECOND]
    else:
        assert landed["committed"] is True and not landed.get("refused"), landed
        assert {pkg + _MOD, pkg + _FIRST, pkg + _SECOND} <= set(prod._tree(ts_repo))


def test_a_failed_assertion_in_the_runs_own_file_is_fixed_rerun_by_its_id_and_lands(ts_repo, tmp_path, pkg) -> None:
    out = _run(ts_repo, tmp_path, pkg, first=_spec("first", 9), second=_SECOND_GREEN, fixed={_FIRST: _FIRST_GREEN},
               red_ids=[f"{_FIRST}::first"])

    assert [c["label"] for c in out["calls"]] == [HALT_FIX_LABEL, HALT_REVERIFY_LABEL], out
    assert out["halted"] is None and out["reverify"]["status_after"] == "pass", out
    assert _land(ts_repo, out["reverify"])["committed"] is True


def test_a_failed_assertion_no_fix_clears_halts_as_the_runs_own(ts_repo, tmp_path, pkg) -> None:
    out = _run(ts_repo, tmp_path, pkg, first=_spec("first", 9), second=_SECOND_GREEN, fixed={},
               red_ids=[f"{_FIRST}::first"])

    assert out["halted"] and out["halted"]["halted"] == "review_blocked", out
    assert [f["node_id"] for f in out["halted"]["failing"]] == [f"{pkg}{_FIRST}::first"]


def test_a_fix_that_breaks_the_second_file_halts(ts_repo, tmp_path, pkg) -> None:
    out = _run(ts_repo, tmp_path, pkg, first=_UNLOADED, second=_SECOND_GREEN,
               fixed={_FIRST: _FIRST_GREEN, _SECOND: _spec("second", 9)}, red_ids=[_FIRST])

    assert out["halted"] and out["halted"]["halted"] == "review_blocked", out
    assert [f["node_id"] for f in out["halted"]["failing"]] == [f"{pkg}{_SECOND}::second"]
