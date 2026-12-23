"""headless.execute feeds the runtime the usage its provider processes report; only the native CLI edge is replaced."""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.codex_runner import workflow as agents
from coordinator_core.ops.workflow_fire import finalizer, headless

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node is required by the workflow runtime")

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN = Path(__file__).parents[2] / "dispatch_emit" / "tests" / "fixtures" / "grind-fixture.golden.mjs"
PROBE_DIR = "coordinator_core/ops/workflow_fire/tests/fixtures"

# A prompt holding `quiet` reports no usage and exits at once; `slow` delays before reporting.
_CLI = """import json, os, pathlib, sys, time
spawns = pathlib.Path({spawns!r})
(spawns / str(os.getpid())).write_text("x")
args = sys.argv[1:]
prompt = sys.stdin.read()
open(args[args.index('-o') + 1], 'w', encoding='utf-8').write('ready')
if {silent!r} not in prompt:
    if 'slow' in prompt:
        time.sleep(3)
    tokens = {tokens}
    print(json.dumps({{'type': 'turn.completed', 'usage': {{'input_tokens': 1, 'output_tokens': tokens}}}}), flush=True)
"""


@pytest.fixture
def edge(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (tmp_path / "codex-home").mkdir()
    spawns = tmp_path / "spawns"
    spawns.mkdir()
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "01a1b63b-acfb-78d1-86f2-a74ad6ca4572")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("COORDINATOR_LOCK_ROOT", str(tmp_path / "locks"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.delenv("COORDINATOR_PROVIDER_EVIDENCE_DIR", raising=False)
    monkeypatch.delenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", raising=False)
    host = SimpleNamespace(admission_file=lambda: "unused", read_recorded_peak=lambda *_a: None)
    monkeypatch.setattr(agents.capacity, "_load_box_memory_host", lambda: host)
    monkeypatch.setattr(agents.capacity, "admit_before_spawn",
                        lambda key, peak, **_kw: SimpleNamespace(admitted=True, peak_gib=peak, reason="ok"))
    monkeypatch.setattr(agents.capacity, "release_spawn", lambda *a, **kw: None)
    monkeypatch.setattr(agents.slot_grant, "check_slot_grant", lambda *a, **kw: (False, None))
    monkeypatch.setattr(agents.admission_post, "post", lambda *a, **kw: {"delivered": True})
    monkeypatch.setattr(agents.admission_post, "record_undelivered", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "preflight_auth", lambda **_kw: None)

    def install(tokens: str = "os.getpid() % 50 + 1", silent: str = "quiet") -> None:
        script = tmp_path / "cli.py"
        script.write_text(_CLI.format(spawns=str(spawns), tokens=tokens, silent=silent), encoding="utf-8")
        monkeypatch.setattr(agents, "resolve_codex", lambda **_kw: [sys.executable, str(script)])

    return SimpleNamespace(repo=repo, spawns=spawns, tmp=tmp_path, install=install)


def _fire(edge, script: Path, *, args: dict | None = None, run_id: str | None = None) -> dict:
    artifacts = edge.tmp / "artifacts"
    artifacts.mkdir()
    (artifacts / "start").touch()
    record = {
        "fire_id": "budget-fire", "script_path": str(script),
        "script_sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
        "repo_root": str(edge.repo), "artifact_dir": str(artifacts), "backend": "codex",
        "journal_path": str(artifacts / "journal.jsonl"), "timeout_s": 120, "args": args or {},
        **({"run_id": run_id} if run_id else {}),
    }
    path = edge.tmp / "record.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return headless.execute(path)


def _script(edge, body: str, name: str = "run.mjs") -> Path:
    path = edge.repo / name
    path.write_text("export const meta={name:'budget-test'};\n" + body, encoding="utf-8")
    return path


def _journal(edge) -> list[dict]:
    text = (edge.tmp / "artifacts" / "journal.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


def test_probe_spend_equals_the_process_receipts(edge) -> None:
    edge.install()
    target = edge.repo / PROBE_DIR
    target.mkdir(parents=True)
    for name in ("budget-probe.mjs", "budget-probe-child.mjs"):
        shutil.copy2(FIXTURES / name, target / name)
    outcome = _fire(edge, target / "budget-probe.mjs")
    assert outcome["exit_code"] == 0, outcome.get("error")
    receipts = [json.loads(path.read_text(encoding="utf-8"))
                for path in (edge.tmp / "artifacts" / "agents").glob("*/process.json")]
    total = sum(receipt["usage_events"][-1]["output_tokens"] for receipt in receipts)
    result = outcome["result"]
    assert len(receipts) == 3
    assert result["spent"] == total > 0
    assert 0 == result["before"] < result["afterRoot"] < result["childSpent"] == total
    assert result["total"] is None and result["backend"] == "codex"
    assert outcome["budget"] == {"spent": total, "known_output_tokens": total, "unknown": [], "total": None}
    last = [event for event in _journal(edge) if event["type"] == "budget"][-1]
    assert {key: last[key] for key in outcome["budget"]} == outcome["budget"]
    assert any(event.get("message") == f"budget spent={total}" for event in _journal(edge))


def test_staged_twin_starts_from_the_first_process_spend(edge, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel

    edge.install(tokens="5")
    run_id = "ask-20261222T000000-abcdef"
    manifest_sha = "a" * 64
    twin_rel = staged_twin_rel(run_id, manifest_sha)
    (edge.repo / twin_rel).parent.mkdir(parents=True)
    twin = _script(edge, "const start = budget.spent();\nawait agent('two');\nreturn {start, end: budget.spent()};",
                   twin_rel)
    twin_sha = hashlib.sha256(twin.read_bytes()).hexdigest()
    manifest = {"path": f"state/warp/{run_id}/manifest.json", "sha256": manifest_sha, "bytes": 2}
    stage = {"twin_sha256": twin_sha, "twin_path": twin_rel, "manifest_handle": manifest}
    monkeypatch.setattr(headless, "_host_gate", lambda *a, **k: ({"stage_reply": stage}, "digest"))
    monkeypatch.setattr(finalizer, "snapshot_contract", lambda repo, script: {
        "files": {twin_rel: twin_sha, manifest["path"]: manifest_sha}, "has_request": False})
    pending = {"handle": manifest, "twin_path": twin_rel}
    root = _script(edge, "await agent('one');\nawait engineOp('gate.host_run', {});\n"
                         "return {stage_pending: " + json.dumps(pending) + "};")
    outcome = _fire(edge, root, run_id=run_id)
    assert outcome["exit_code"] == 0, outcome.get("error")
    assert outcome["result"] == {"start": 5, "end": 10}
    assert outcome["budget"]["spent"] == 10


def test_unknown_usage_admits_every_queued_agent_and_records_no_spend(edge) -> None:
    edge.install(tokens="5")
    root = _script(edge, "await parallel(Array.from({length: 12}, (_, i) =>\n"
                         "  () => agent(i === 0 ? 'quiet' : `slow ${i}`)));\nreturn {};")
    outcome = _fire(edge, root)
    assert outcome["exit_code"] == 0, outcome.get("error")
    assert len(list(edge.spawns.iterdir())) == 12
    assert outcome["budget"]["spent"] is None and outcome["budget"]["unknown"]
    assert outcome["budget"]["known_output_tokens"] == 55


def test_an_agent_succeeding_without_usage_lets_the_run_finish(edge) -> None:
    edge.install(tokens="5")
    root = _script(edge, "await agent('quiet');\nawait agent('two');\nawait agent('three');\n"
                         "return {spent: budget.spent(), again: budget.spent()};")
    outcome = _fire(edge, root)
    assert outcome["exit_code"] == 0, outcome.get("error")
    assert outcome["result"] == {"spent": 10, "again": 10}
    assert len(list(edge.spawns.iterdir())) == 3
    assert sum("lower bound" in str(event.get("message")) for event in _journal(edge)) == 1
    assert outcome["budget"]["spent"] is None
    assert outcome["budget"]["known_output_tokens"] == 10
    assert len(outcome["budget"]["unknown"]) == 1


def test_golden_grind_script_reaches_an_agent_request(edge) -> None:
    edge.install()
    script = edge.repo / "grind.mjs"
    shutil.copy2(GOLDEN, script)
    args = {"run_stamp": "20261222T000000Z", "script_path": "grind.mjs",
            "profile_dir": "profiles", "repo_root": str(edge.repo)}
    outcome = _fire(edge, script, args=args)
    assert any(event["type"] == "agent" for event in _journal(edge)), outcome.get("error")
    assert "ReferenceError" not in json.dumps(_journal(edge)) + str(outcome.get("error"))


def test_direct_start_accepts_only_the_runs_own_start_launcher(tmp_path, monkeypatch):
    from coordinator_core.hooks import submit_engine_ask
    from coordinator_core.ops.dispatch_emit import minted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    run_id = "warp-2026-12-10-demo-20261210T120000-abc123"
    root = (tmp_path / "launcher-repo").resolve()
    (root / ".git").mkdir(parents=True)
    record_dir(root, run_id).mkdir(parents=True, exist_ok=True)
    rel = f"{RUN_DIR_ROOT}/{run_id}.workflow.mjs"
    script = root / rel
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// the run's script\n", encoding="utf-8")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    script.with_name(script.name + ".emitted.json").write_text(json.dumps({"sha256": digest}), encoding="utf-8")
    token = minted_run.start_args(root, run_id, wait=False, check_engine=False)["fire_args"]["runToken"]
    source = submit_engine_ask.write_direct_start_script(root, run_id, rel, {"repoRoot": root.as_posix(), "runToken": token}).read_bytes()

    def receipt(name):
        launcher = script.parent / name
        launcher.write_bytes(source)
        record = {"run_id": run_id, "script_path": str(launcher),
                  "script_sha256": hashlib.sha256(source).hexdigest()}
        return headless._direct_start_receipt(root, script.resolve(), record)

    assert receipt(f"{run_id}.start-0123456789ab.workflow.mjs")["run_id"] == run_id
    assert receipt("defer-0123456789ab.workflow.mjs")["run_id"] == run_id
    with pytest.raises(ValueError, match="no unstarted host-emitted root"):
        receipt("warp-2026-12-10-other-20261210T120000-def456.start-0123456789ab.workflow.mjs")
