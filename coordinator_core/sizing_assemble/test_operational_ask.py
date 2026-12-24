"""classify_ask: the 8fbdea-shaped coordination ask is operational; code asks and unknowns fail closed to code."""
import os
import subprocess
import sys
from pathlib import Path

import yaml

from coordinator_core.roadmap import prep_gate
from coordinator_core.sizing_assemble import UNWIRED_MARKER
from coordinator_core.sizing_assemble.ask_class import (
    ASK_CLASS_CODE,
    ASK_CLASS_OPERATIONAL,
    OPS_ASK_8FBDEA,
    classify_ask,
)
from coordinator_core.testing.git_template import git_template_session, init_repo_from_template  # noqa: F401

R1_TEXT = (
    "Engine-ask sizing misrouted an operational coordination ask as a production code change: "
    "ask-20261221T222703-8fbdea was sized as 'production per-idle-EM entry point', excluded installed "
    "observations, and blocked before plan because no entry point was named. Make sizing classify a "
    "coordination/operations ask as such, so it does not demand a code entry point, with a regression "
    "test built from that ask's shape."
)


def test_classify_8fbdea_is_operational():
    assert classify_ask(OPS_ASK_8FBDEA) == ASK_CLASS_OPERATIONAL


def test_classify_r1_text_is_code():
    assert classify_ask(R1_TEXT) == ASK_CLASS_CODE


def test_classify_py_path_forces_code():
    text = OPS_ASK_8FBDEA + " Also see coordinator_core/sizing_assemble/__init__.py."
    assert classify_ask(text) == ASK_CLASS_CODE
    assert classify_ask("ask each EM to check foo.py") == ASK_CLASS_CODE


def test_classify_invoke_op_forces_code():
    assert classify_ask(OPS_ASK_8FBDEA + " Use `coordinator-invoke sizing.assemble`.") == ASK_CLASS_CODE


def test_classify_code_verb_forces_code():
    assert classify_ask("Ask the EMs to fix the router bug and report back.") == ASK_CLASS_CODE


def test_classify_near_miss_code_asks_fail_closed():
    assert classify_ask("Collect observations across EMs and expose them in the dashboard") == ASK_CLASS_CODE
    assert classify_ask("Check installed observations") == ASK_CLASS_CODE
    assert classify_ask("Ask each idle EM to report whether the warm server is installed") == ASK_CLASS_OPERATIONAL


def test_classify_a_behaviour_change_across_ems_is_code():
    assert classify_ask("Make every EM report its state on start") == ASK_CLASS_CODE
    assert classify_ask("Ensure each idle EM relays its observations to the Group EM") == ASK_CLASS_CODE
    assert classify_ask("EMs should report back automatically when a box is idle") == ASK_CLASS_CODE
    assert classify_ask("From now on, peers confirm the install before they report") == ASK_CLASS_CODE


def test_classify_unknown_defaults_to_code():
    assert classify_ask("") == ASK_CLASS_CODE
    assert classify_ask("something vague") == ASK_CLASS_CODE


_REPO = Path(__file__).resolve().parents[2]
_SIZING = "state/sizings/2026-12-01-x.yaml"
_ENTRY = "from coordinator_core.sizing_assemble import main; import sys; sys.exit(main(sys.argv[1:]))"
_CRITERION = "Peer EMs report per-idle-EM status"


def _env():
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in (str(_REPO), *sys.path) if p)}
    for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        env[key] = "4"
    env.pop("COORDINATOR_SESSION_ID", None)
    return env


def _sizing_cli(root: Path, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", _ENTRY, *argv],
        cwd=root, env=_env(), capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _git_root(tmp_path: Path) -> Path:
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    init_repo_from_template(tmp_path)
    return tmp_path


def _size(root: Path, intent: str, *extra: str) -> tuple[subprocess.CompletedProcess, dict]:
    proc = _sizing_cli(
        root, "--tshirt", "M", "--intent", intent, "--exit-criterion", _CRITERION,
        "--interaction-mode", "ceo", "--write", _SIZING, *extra,
    )
    path = root / _SIZING
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    return proc, doc


def test_cli_operational_ask_records_class_and_no_unwired(tmp_path):
    proc, doc = _size(_git_root(tmp_path), OPS_ASK_8FBDEA)
    assert proc.returncode == 0, proc.stderr
    assert doc["ask_class"] == ASK_CLASS_OPERATIONAL
    assert "UNWIRED" not in doc["exit_criterion"]["statement"]
    assert "UNWIRED" not in proc.stderr


def test_cli_code_ask_records_class_and_keeps_unwired(tmp_path):
    proc, doc = _size(_git_root(tmp_path), R1_TEXT)
    assert proc.returncode == 0, proc.stderr
    assert doc["ask_class"] == ASK_CLASS_CODE
    assert UNWIRED_MARKER in doc["exit_criterion"]["statement"]


def test_resize_to_operational_drops_a_stale_marker(tmp_path):
    root = _git_root(tmp_path)
    _, doc = _size(root, "ship it")
    assert UNWIRED_MARKER in doc["exit_criterion"]["statement"]
    proc, doc = _size(root, OPS_ASK_8FBDEA)
    assert proc.returncode == 0, proc.stderr
    assert doc["ask_class"] == ASK_CLASS_OPERATIONAL
    assert "UNWIRED" not in doc["exit_criterion"]["statement"]


def test_resize_without_intent_classifies_the_on_disk_intent(tmp_path):
    root = _git_root(tmp_path)
    _size(root, OPS_ASK_8FBDEA)
    proc = _sizing_cli(
        root, "--tshirt", "M", "--exit-criterion", _CRITERION,
        "--interaction-mode", "ceo", "--write", _SIZING,
    )
    assert proc.returncode == 0, proc.stderr
    doc = yaml.safe_load((root / _SIZING).read_text(encoding="utf-8"))
    assert doc["ask_class"] == ASK_CLASS_OPERATIONAL
    assert "UNWIRED" not in doc["exit_criterion"]["statement"]


def _plan_gate(root: Path, accepted: str) -> dict:
    sizing = root / "state" / "sizings" / "2026-12-21-ops.yaml"
    sizing.parent.mkdir(parents=True, exist_ok=True)
    sizing.write_text(
        f"ask_class: operational\nexit_criterion:\n  statement: {_CRITERION}\n  accepted: {accepted}\n",
        encoding="utf-8",
    )
    plans = root / "docs" / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    plan = plans / "2026-12-21-fixture.md"
    plan.write_text(
        "---\ntitle: fixture\nstatus: draft\ncreated: 2026-12-21\nauthor: fixture-session\n"
        "census: []\ncapabilities: []\nprime_exit_criterion:\n"
        f"  statement: {_CRITERION}\n  derived_from: state/sizings/2026-12-21-ops.yaml\n---\n\n# Fixture\n\n"
        "## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: Ship the thing\n"
        "  body: Add the SPINE predicate and pin it with a failing-first test.\n"
        "  change_kind: code-edit\n  surface: coordinator_core/roadmap/prep_gate.py\n"
        "  writes: [coordinator_core/roadmap/prep_gate.py]\n  queue_scope: project\n  disposition: open\n```\n",
        encoding="utf-8",
    )
    (root / "coordinator_core").mkdir(parents=True, exist_ok=True)
    return prep_gate.gate_plan(root, plan)


def test_plan_inheriting_an_accepted_operational_statement_is_not_unwired(tmp_path):
    accepted = '{pm_quote: "yes", on: "2026-12-21", mode: pm}'
    prime = _plan_gate(tmp_path, accepted)["classes"]["PRIME_EXIT"]
    assert prime.get("kind") != "prime-exit-unwired", prime
    assert prime["status"] == "PASS", prime


def test_plan_with_the_same_statement_and_no_accepted_record_is_unwired(tmp_path):
    prime = _plan_gate(tmp_path, "null")["classes"]["PRIME_EXIT"]
    assert prime.get("kind") == "prime-exit-unwired"
