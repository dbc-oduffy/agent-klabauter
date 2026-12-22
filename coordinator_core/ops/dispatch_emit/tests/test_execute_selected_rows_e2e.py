"""A selected-rows stage executed as source edits end to end: the registered ops, both scripts under node with stub
agents, and the fenced landing."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep, review_reverify
from coordinator_core.ops.dispatch_emit import execute_selected_rows_op as op
from coordinator_core.ops.dispatch_emit import selected_rows_execute_compose as compose
from coordinator_core.ops.dispatch_emit import source_only_contract as soc
from coordinator_core.ops.dispatch_emit import stage_selected_rows_op as stage_op
from coordinator_core.ops.dispatch_emit import staged_stall, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.ask_fanout_contract import run_base_rel
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _compose
from coordinator_core.ops.dispatch_emit.tests.test_execute_selected_rows_op import _widen_declared
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_landing_integrity import (  # noqa: F401
    _git,
    _review_verdict_present,
    repo,
)
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_source_only import (
    _commit,
    _sha,
    _write,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    pytest.mark.skipif(shutil.which("node") is None, reason="node absent"),
]

SESSION = "sess-1"
PLAN_REL = "docs/plans/2026-12-22-source-only-e2e.md"
SIZING_REL = "state/sizings/2026-12-22-source-only-e2e.yaml"
EARLIER_NOTE = "# this was added before entry\n"
ROW_NOTE = "# this is what the row added\n"

SIZING = """schema: sizing-object
name: source-only-e2e
estimate:
  tshirt: M
route: plan
requirement_register:
  rows:
  - id: R1
    source_text: first
    anchor: relayed
    surface: internal
    status: open
    claimed_by: []
"""

_HEAD = f"""---
title: fixture
status: approved
sizing_object: {SIZING_REL}
register_claims:
  sizing: {SIZING_REL}
  rows: [R1]
---
# Fixture

## Tasks

```yaml plan-tasks
"""


def _row(row_id: str, writes: list[str], extra: str = "") -> str:
    listed = "".join(f"    - {w}\n" for w in writes)
    return (
        f"- id: {row_id}\n  title: row {row_id}\n  change_kind: code-edit\n  surface: {writes[0]}\n"
        f"  writes:\n{listed}  register_rows: [R1]\n{extra}"
    )


EM_ROW = """- id: E1
  title: EM performed check
  change_kind: code-edit
  performer: em
  register_rows: [R1]
  test_criterion:
    kind: pytest
    tests:
      - tests/test_em.py
  depends_on:
    - chunk: C0
      gate_kind: output-consumption-runtime
"""


def _plan(*rows: str) -> str:
    return _HEAD + "".join(rows) + "```\n"


@pytest.fixture(autouse=True)
def _no_fires(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda root, run_id: [])


def _fixture(root: Path, plan: str, files: dict[str, str]) -> str:
    for rel, text in ((".gitignore", "scratch/\n*.ran\n__pycache__/\n"), (PLAN_REL, plan), (SIZING_REL, SIZING)):
        _write(root, rel, text)
    for rel, text in files.items():
        _write(root, rel, text)
    return _commit(root, "fixture")


def _stage(root: Path, **extra) -> None:
    params = {"run_id": "r1", "plan_path": PLAN_REL, "rows": ["C0"], **extra}
    reply = stage_op._handler(params, repo_root=root)
    assert reply.get("ok") is True, reply
    _write(root, "state/warp/r1/run.json", json.dumps({"sizing_rel": SIZING_REL}))


def _shas(root: Path) -> dict:
    return {
        "run_id": "r1", "session_id": SESSION,
        "receipt_sha256": _sha(root, "stage-receipt.json"), "manifest_sha256": _sha(root, "manifest.json"),
    }


def _execute(root: Path, params: dict) -> dict:
    return op._handler(params, repo_root=root)


def _nothing_written(root: Path) -> None:
    assert not list((root / "scratch" / "warp").glob("r1.source-only*"))
    assert not (record_dir(root, "r1") / soc.RECORD_NAME).exists()


_HARNESS = r"""
const fs = require('fs');
const readline = require('readline');
const [scriptPath, argsJson] = process.argv.slice(2);
const pending = new Map();
let seq = 0;
readline.createInterface({ input: process.stdin }).on('line', (line) => {
  const m = JSON.parse(line);
  pending.get(m.id)(m.value);
  pending.delete(m.id);
});
const call = (msg) => new Promise((resolve) => {
  const id = ++seq;
  pending.set(id, resolve);
  process.stdout.write(JSON.stringify({ id, ...msg }) + '\n');
});
const engineOp = (op, params) => call({ kind: 'op', op, params });
const agent = (prompt, opts) => call({ kind: 'agent', prompt, opts });
const phase = () => {};
const log = () => {};
const parallel = (thunks) => Promise.all(thunks.map((t) => t()));
const sleep = () => new Promise((r) => setTimeout(r, 250));
const src = fs.readFileSync(scriptPath, 'utf8').replace(/^export /m, '');
const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;
const run = new AsyncFunction('args', 'engineOp', 'agent', 'phase', 'parallel', 'log', 'sleep', src);
run(JSON.parse(argsJson), engineOp, agent, phase, parallel, log, sleep).then(
  (value) => { process.stdout.write(JSON.stringify({ kind: 'done', value: value ?? null }) + '\n'); process.exit(0); },
  (error) => { process.stderr.write(String(error && error.stack || error)); process.exit(1); },
);
"""


class Workflow:
    """Runs a composed script under node; engine ops run in process, agents are `agent_stub`."""

    def __init__(self, root: Path, tmp_path: Path, agent_stub):
        self.root = root
        self.agent_stub = agent_stub
        self.harness = tmp_path / "harness.js"
        self.harness.write_text(_HARNESS, encoding="utf-8", newline="\n")
        self.ops: list[tuple[str, dict, dict]] = []
        self.prompts: list[str] = []

    def _op(self, name: str, params: dict) -> dict:
        if name == compose.OP_EXECUTE_SELECTED_ROWS:
            reply = _execute(self.root, {**params, "session_id": SESSION})
        else:
            assert name == compose.OP_TERMINAL_COMMIT, name
            reply = terminal_commit._handler(params, repo_root=self.root / ".git")
        self.ops.append((name, params, reply))
        return reply

    def fire(self, reply: dict) -> dict:
        proc = subprocess.Popen(
            [shutil.which("node"), str(self.harness), reply["script_path"], json.dumps(reply["fire_args"])],
            cwd=str(self.root), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", **no_console_creationflags(),
        )
        try:
            for line in proc.stdout:
                msg = json.loads(line)
                if msg["kind"] == "done":
                    return msg["value"]
                if msg["kind"] == "op":
                    value = self._op(msg["op"], msg["params"])
                else:
                    self.prompts.append(msg["prompt"])
                    value = self.agent_stub(msg["prompt"], msg["opts"])
                proc.stdin.write(json.dumps({"id": msg["id"], "value": value}) + "\n")
                proc.stdin.flush()
            raise AssertionError(f"script ended with no result: {proc.stderr.read()}")
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=30)

    def steps(self) -> list[str]:
        return [p.get("step", "") for n, p, _ in self.ops if n == compose.OP_EXECUTE_SELECTED_ROWS]


class Agents:
    """The row executor applies `edits`; the reviewer preps the run and appends `review_edit` to one file."""

    def __init__(self, root: Path, edits: dict[str, str], review_edit: tuple[str, str] | None = None):
        self.root, self.edits, self.review_edit = root, edits, review_edit
        self.executors: list[str] = []
        self.preps: list[dict] = []
        self.diffs: list[str] = []

    def __call__(self, prompt: str, opts: dict) -> dict:
        if "review.prep '" in prompt:
            return self._review(prompt)
        self.executors.append(opts["label"])
        for rel, text in self.edits.items():
            _write(self.root, rel, text)
        return {"status": "done", "paths": sorted(self.edits), "detail": ""}

    def _review(self, prompt: str) -> dict:
        def _value(name: str) -> str:
            return re.findall(rf"^{name}: (.+)$", prompt, re.MULTILINE)[-1].strip()

        raw = re.search(r"review\.prep '(\{.*?\})' --repo", prompt).group(1)
        for name in ("plan_path", "group_index", "group_count"):
            raw = raw.replace(f"<{name}>", _value(name))
        prep = review_prep._handler({**json.loads(raw), "session_id": SESSION}, repo_root=self.root)
        assert not prep.get("error"), prep
        self.preps.append(prep)
        slices = prep["slices"]
        if not slices:
            return {"prep": prep}
        self.diffs += [(self.root / s["diff_path"]).read_text(encoding="utf-8") for s in slices]
        if self.review_edit:
            rel, text = self.review_edit
            _write(self.root, rel, (self.root / rel).read_text(encoding="utf-8") + text)
        sidecar = slices[0]["sidecar_path"]
        _write(self.root, sidecar, "reviewed\n")
        return {"prep": prep, "review": {
            "slice_id": slices[0]["id"], "sidecar_path": sidecar, "verdict": "OK", "findings": 0, "applied": 1,
            "out_of_slice": 0, "em_may_think_differently": [], "brief_conformance": [],
        }}


def _assert_no_test_step(text: str) -> None:
    assert "host_test_leg" not in text
    assert "review.reverify" not in text
    assert not compose._RUN_TESTS_TEXT.search(text), compose._RUN_TESTS_TEXT.search(text)


def _committed_since(root: Path, base: str) -> set[str]:
    return set(_git(["log", "--name-only", "--format=", f"{base}..HEAD"], root).split())


def test_the_source_and_land_scripts_commit_the_fence_and_leave_the_rest_owed(repo, tmp_path):
    root = repo.resolve()
    plan = _plan(_row("C0", ["pkg/c0.py", "tests/test_c0.py"]), _row("C1", ["pkg/c1.py", "tests/test_c1.py"]), EM_ROW)
    base = _fixture(root, plan, {"pkg/c0.py": "one = 1\n"})
    _stage(root)
    shas = _shas(root)

    for name in ("stage-receipt.json", "manifest.json"):
        path = record_dir(root, "r1") / name
        held = path.read_bytes()
        path.write_bytes(held + b" ")
        refused = _execute(root, shas)
        assert refused["ok"] is False and name in refused["refusal"], refused
        _nothing_written(root)
        path.write_bytes(held)

    source = _execute(root, shas)
    assert source.get("ok") is True, source
    agents = Agents(
        root,
        {"pkg/c0.py": "one = 1\ntwo = 2\n", "tests/test_c0.py": "def test_c0():\n    assert True\n"},
        review_edit=("pkg/c0.py", "three = 3\n"),
    )
    flow = Workflow(root, tmp_path, agents)

    drained = flow.fire(source)

    assert drained["ok"] is True and drained["tests_status"] == "owed", drained
    land = _execute(root, {**shas, "step": "land"})
    assert land.get("ok") is True, land
    source_script = Path(source["script_path"]).read_text(encoding="utf-8")
    land_script = Path(land["script_path"]).read_text(encoding="utf-8")
    for script in (source_script, land_script):
        assert "host_test_leg" not in script and "review.reverify" not in script
        compose.assert_source_only(script)
    assert "dispatch.terminal_commit" in land_script and "Review wave" in land_script

    landed = flow.fire(land)

    assert landed["ok"] is True and landed["commit"]["committed"] is True, landed
    assert agents.executors == ["C0"] and agents.preps
    assert "test" not in flow.steps()
    for prompt in flow.prompts:
        _assert_no_test_step(prompt)
    committed = _committed_since(root, base)
    assert {"pkg/c0.py", "tests/test_c0.py"} <= committed
    assert not committed & {"pkg/c1.py", "tests/test_c1.py", "tests/test_em.py"}
    assert _git(["show", "HEAD:pkg/c0.py"], root) == "one = 1\ntwo = 2\nthree = 3"
    every_test = {"tests/test_c0.py", "tests/test_c1.py", "tests/test_em.py"}
    for owed in (source["owed_to_em"], drained["owed_to_em"], landed["commit"]["owed_to_em"]):
        assert {r["id"] for r in owed["rows"]} == {"C1", "E1"}, owed
        assert every_test <= {t["target"] for t in owed["tests"]}, owed
    assert "owed to the EM: rows" in landed["commit"]["landed"]
    assert "verified by: no test ids recorded" in landed["commit"]["landed"]
    assert landed["measured"] is None


def test_a_narrow_exact_list_runs_only_its_module(repo, tmp_path, monkeypatch):
    root = repo.resolve()
    modules = [f"tests/test_mod{i}.py" for i in range(6)]
    marker = (
        "from pathlib import Path\n\nPath(__file__).with_suffix('.ran').write_text('1')\n\n\n"
        "def test_it():\n    assert True\n"
    )
    plan = _plan(_row("C0", ["pkg/c0.py", "pkg/new.py"]))
    _fixture(root, plan, {"pkg/c0.py": "one = 1\n", **{m: marker for m in modules}})
    _stage(root, exact_tests=[modules[0]])
    monkeypatch.setattr(
        "coordinator_core.ops.dispatch_emit.tests.test_execute_selected_rows_op.DECLARED", modules
    )
    _widen_declared(root)
    jobs: list = []
    spawn = op.spawn_detached

    def _spawn(repo_root, script, args):
        jobs.append(args)
        return spawn(repo_root, script, args)

    monkeypatch.setattr(op, "spawn_detached", _spawn)
    source = _execute(root, _shas(root))
    assert source.get("ok") is True and source["rows"] == ["C0"] and source["exact_tests"] == [modules[0]], source
    script = Path(source["script_path"]).read_text(encoding="utf-8")
    assert script.count("] = _runRow(") == 1
    for absent in ("phase('Review", "dispatch.terminal_commit", "review.reverify", "host_test_leg"):
        assert absent not in script
    agents = Agents(root, {"pkg/c0.py": "one = 1\ntwo = 2\n", "pkg/new.py": "x = 1\n"})

    drained = Workflow(root, tmp_path, agents).fire(source)

    assert drained["drained"] is True and drained["exact_tests"]["status"] == "pass", drained
    assert agents.executors == ["C0"]
    assert len(jobs) == 1
    assert jobs[0][jobs[0].index("--") + 1:] == [modules[0]]
    assert sorted(p.name for p in (root / "tests").glob("*.ran")) == ["test_mod0.ran"]


def _n2_stage(root: Path) -> tuple[str, str]:
    """A large agent commit after the run base and before the stage; returns (run base, work-entry text)."""
    start = "one = 1\n"
    base = _fixture(root, _plan(_row("C0", ["pkg/c0.py", "tests/test_c0.py"])), {"pkg/c0.py": start})
    entry = start + EARLIER_NOTE + "".join(f"earlier_{i} = {i}\n" for i in range(300))
    _write(root, "pkg/c0.py", entry)
    _commit(root, "earlier work\n\nSession-Id: abc-123")
    _write(root, run_base_rel("r1"), base + "\n")
    _stage(root)
    return base, entry


def test_lines_committed_before_work_entry_are_neither_credited_nor_lost(repo, tmp_path):
    root = repo.resolve()
    base, entry = _n2_stage(root)
    earlier = _git(["rev-parse", "HEAD"], root)
    shas = _shas(root)
    source = _execute(root, shas)
    assert source.get("ok") is True, source
    added = ROW_NOTE + "OTHER = 2\n"
    agents = Agents(root, {"pkg/c0.py": entry + added, "tests/test_c0.py": "def test_c0():\n    assert True\n"})
    flow = Workflow(root, tmp_path, agents)
    assert flow.fire(source)["drained"] is True

    result = soc.read_result(root, "r1")
    assert soc.entry_and_post(root, "r1", "pkg/c0.py") == (entry.encode(), (entry + added).encode())
    assert result["run_base_sha"] == base
    land = _execute(root, {**shas, "step": "land"})
    assert land.get("ok") is True, land

    landed = flow.fire(land)

    assert landed["ok"] is True and landed["commit"]["committed"] is True, landed
    diff = "".join(agents.diffs)
    assert "+OTHER = 2" in diff and "earlier_7 = 7" not in [ln[1:] for ln in diff.split("\n") if ln.startswith("+")]
    assert EARLIER_NOTE.strip() not in [ln[1:] for ln in diff.split("\n") if ln.startswith("+")]
    patch = _git(["diff", earlier, "HEAD", "--", "pkg/c0.py"], root)
    assert [ln for ln in patch.split("\n") if ln.startswith(("+", "-")) and not ln.startswith(("+++", "---"))] == [
        "+" + ln for ln in added.rstrip("\n").split("\n")
    ]
    assert (root / "pkg/c0.py").read_text(encoding="utf-8") == entry + added
    assert _git(["show", "HEAD:pkg/c0.py"], root) + "\n" == entry + added
    manifest = json.loads((record_dir(root, "r1") / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["run_base_sha"] == base

    prefix = Path(agents.preps[0]["pre_review_manifest"]).parent.name.removesuffix(".pre-review")
    listed = review_reverify._handler(
        {"base": base, "slice_prefix": prefix, "session_id": SESSION, "run_key": "r1"}, repo_root=root
    )
    assert [row["text"].strip() for row in listed["comment_findings"]] == [ROW_NOTE.strip()], listed


def test_a_file_edited_between_stage_and_execute_is_refused(repo):
    root = repo.resolve()
    _base, entry = _n2_stage(root)
    _write(root, "pkg/c0.py", entry + "moved = 1\n")

    refused = _execute(root, _shas(root))

    assert refused["ok"] is False and "pkg/c0.py" in refused["refusal"], refused
    _nothing_written(root)
    assert (root / "pkg/c0.py").read_text(encoding="utf-8") == entry + "moved = 1\n"


def test_an_ordinary_ask_composes_the_same_after_a_source_only_compose(repo):
    root = repo.resolve()
    before = _compose()
    _fixture(root, _plan(_row("C0", ["pkg/c0.py"])), {"pkg/c0.py": "one = 1\n"})
    _stage(root)
    reply = _execute(root, _shas(root))
    assert reply.get("ok") is True, reply

    assert _compose() == before
