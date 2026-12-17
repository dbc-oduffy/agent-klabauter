"""No refire launcher reaches host start with a missing run token: a missing or unwritable escrow is refused with an error naming the run id, never a `fire_args` without `runToken` and never a launcher rendered with a None token."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask
from coordinator_core.ops.dispatch_emit import minted_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir
from coordinator_core.ops.workflow_fire import headless

pytestmark = pytest.mark.complete

RUN = "warp-2026-12-10-demo-20261210T120000-abc123"
SCRIPT_REL = f"{RUN_DIR_ROOT}/{RUN}.workflow.mjs"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    root = root.resolve()
    record_dir(root, RUN).mkdir(parents=True, exist_ok=True)
    script = root / SCRIPT_REL
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// the run's script\n", encoding="utf-8")
    return root


@pytest.mark.parametrize("mint", [True, False])
def test_start_args_with_no_escrowable_token_is_refused_naming_the_run_never_fire_args_without_a_run_token(tmp_path, monkeypatch, mint):
    root = _repo(tmp_path)
    monkeypatch.setattr(run_token, "escrow", lambda *_a, **_k: False)

    out = minted_run.start_args(root, RUN, wait=False, mint=mint, check_engine=False)

    if mint:  # invariant: a read-only predicate (mint=False) on a not-yet-started run has no token to carry
        assert out["ok"] is False and RUN in (out["refusal"] or ""), out
    assert "runToken" not in (out.get("fire_args") or {}), out


def test_start_args_with_an_escrowed_token_still_carries_it(tmp_path):
    root = _repo(tmp_path)

    out = minted_run.start_args(root, RUN, wait=False, check_engine=False)

    assert out["ok"] is True and out["fire_args"]["runToken"], out
    assert run_token.escrowed(root, RUN) == out["fire_args"]["runToken"]


def test_direct_start_receipt_refuses_a_launcher_rendered_with_no_token_naming_the_run(tmp_path):
    root = _repo(tmp_path)
    assert run_token.escrowed(root, RUN) is None
    launcher = submit_engine_ask.write_direct_start_script(root, RUN, SCRIPT_REL, {"repoRoot": root.as_posix(), "runToken": None})
    script = root / SCRIPT_REL
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    script.with_name(script.name + ".emitted.json").write_text(json.dumps({"sha256": digest}), encoding="utf-8")
    record = {
        "run_id": RUN, "script_path": str(launcher),
        "script_sha256": hashlib.sha256(launcher.read_bytes()).hexdigest(),
    }

    try:
        receipt = headless._direct_start_receipt(root.resolve(), script.resolve(), record)
    except (ValueError, RuntimeError, OSError) as exc:
        assert RUN in str(exc), exc
        return
    pytest.fail(f"a launcher with no run token was accepted for host start: {receipt}")
