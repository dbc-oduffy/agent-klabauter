"""A stale verdict pin caused by a live sibling parks the landing run on it, wakes on the sibling's end, and lands
after a fresh review pass; a stale path with no live non-kin owner keeps the refusal."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import (
    ask_compose, co_tenant_cycle, co_tenant_owner, land_run, live_run_index, run_token, stage_wait, verdict_pin_wait,
)
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED, PARKED_REPLY_KEY, RESUME_RUN_ID_ARG
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import RUN, SELF, repo  # noqa: F401  (fixture)
from coordinator_core.ops.dispatch_emit.tests.test_verdict_pin_refire_latest_pass import (
    _BASE_1, _BASE_2, _review, _store_pass,
)
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_stage_handle as handle
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import stage_root  # noqa: F401  (fixture)
from coordinator_core.session.touch_record import compute_content_hash
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SIBLING = "ask-20261201T170000-bbbbbb"
SIZING = "docs/sizing/waiter.yaml"
OTHER_SIZING = "docs/sizing/sibling.yaml"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))


def _reviewed_then_changed(root: Path) -> dict:
    """The run reviewed `src/a.py` at `a = 1`; the tree now carries `a = 2`. Returns the inline review."""
    prod._author(root, "src/a.py", "a = 1\n")
    prod._declare(root, "src/a.py")
    prod._record_dir(root)
    review = _review(root, _store_pass(root, _BASE_1, {"src/a.py": compute_content_hash(root / "src/a.py")}))
    prod._author(root, "src/a.py", "a = 2\n")
    return review


def _mint_waiter(root: Path) -> None:
    run_token.mint(root, RUN, prod.SCRIPT, session_id=SELF, sizing_rel=SIZING)


def _mint_sibling(root: Path, sizing_rel: str | None = OTHER_SIZING) -> None:
    run_token.mint(root, SIBLING, "s.mjs", marker=True, session_id="sibling-sess", sizing_rel=sizing_rel)
    live_run_index.stage(root, SIBLING, ["src/a.py"], time.time())


def _spooled_args(root: Path) -> list:
    return [
        json.loads(spool.read_entry(spool.entry_path(str(root), sid))[1])["tool_input"]["args"]
        for sid in spool.list_pending(str(root))
    ]


def test_a_stale_pin_from_a_live_sibling_parks_wakes_on_its_end_and_lands_after_a_re_review(repo) -> None:  # noqa: F811
    review = _reviewed_then_changed(repo)
    _mint_waiter(repo)
    _mint_sibling(repo)

    out = prod._land(repo, inline_review=review)

    assert out["committed"] is False and out.get("refused") is None, out
    assert out["parked"] == "stage-wait" and out["paths"] == ["src/a.py"], out
    assert out["waiting"]["blockers"] == [SIBLING], out
    record = stage_wait.read(repo, RUN)
    assert record["reason"] == "verdict-pin-wait" and record["blockers"] == [SIBLING], record
    assert _spooled_args(repo) == []

    run_token.consume(repo, SIBLING)

    (args,) = _spooled_args(repo)
    assert args["sizing"] == SIZING and args[RESUME_RUN_ID_ARG] == RUN

    _store_pass(repo, _BASE_2, {"src/a.py": compute_content_hash(repo / "src/a.py")})
    again = prod._land(repo, inline_review=review)

    assert again["committed"] is True, again


def test_a_stale_pin_with_no_live_sibling_still_refuses(repo) -> None:  # noqa: F811
    review = _reviewed_then_changed(repo)
    _mint_waiter(repo)

    out = prod._land(repo, inline_review=review)

    assert out["committed"] is False and out["refused"] == land_run.VERDICT_PIN_STALE, out
    assert stage_wait.read(repo, RUN) is None


def test_a_stale_pin_from_a_sibling_of_the_same_sizing_still_refuses(repo) -> None:  # noqa: F811
    review = _reviewed_then_changed(repo)
    _mint_waiter(repo)
    _mint_sibling(repo, sizing_rel=SIZING)

    out = prod._land(repo, inline_review=review)

    assert out["committed"] is False and out["refused"] == land_run.VERDICT_PIN_STALE, out
    assert stage_wait.read(repo, RUN) is None


def test_the_stage_wait_literal_is_equal_across_land_run_and_ask_compose() -> None:
    assert land_run.STAGE_WAIT_PARKED == ask_compose._STAGE_WAIT_PARKED


def test_a_sibling_whose_wait_would_close_a_need_cycle_keeps_the_refusal(repo, monkeypatch) -> None:  # noqa: F811
    review = _reviewed_then_changed(repo)
    _mint_waiter(repo)
    _mint_sibling(repo)
    monkeypatch.setattr(co_tenant_cycle, "cycle_through", lambda root, needer, owner: (needer, owner, needer))

    out = prod._land(repo, inline_review=review)

    assert out["refused"] == land_run.VERDICT_PIN_STALE, out
    assert stage_wait.read(repo, RUN) is None


def test_a_launcherless_halted_owner_is_not_waited_on(repo, monkeypatch) -> None:  # noqa: F811
    _mint_waiter(repo)
    _mint_sibling(repo)
    assert verdict_pin_wait.live_sibling_owners(repo, RUN, ["src/a.py"]) == {"src/a.py": SIBLING}
    monkeypatch.setattr(co_tenant_owner, "_launcherless_halted", lambda root, rid: rid == SIBLING)

    assert verdict_pin_wait.live_sibling_owners(repo, RUN, ["src/a.py"]) is None


def test_a_stale_path_set_with_one_unowned_path_keeps_the_refusal(repo) -> None:  # noqa: F811
    _mint_waiter(repo)
    _mint_sibling(repo)

    assert verdict_pin_wait.live_sibling_owners(repo, RUN, ["src/a.py"]) == {"src/a.py": SIBLING}
    assert verdict_pin_wait.live_sibling_owners(repo, RUN, ["src/a.py", "src/unowned.py"]) is None
    assert verdict_pin_wait.live_sibling_owners(repo, RUN, []) is None


def test_an_owner_that_ended_before_the_wait_record_landed_clears_it(repo, monkeypatch) -> None:  # noqa: F811
    _mint_waiter(repo)
    _mint_sibling(repo)
    real = run_token.is_live
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: False if rid == SIBLING else real(root, rid))

    parked = verdict_pin_wait.park(repo, RUN, {"src/a.py": SIBLING}, ["src/a.py"])

    assert parked is None
    assert stage_wait.read(repo, RUN) is None


_COMMIT_PARK = {
    "committed": False, "sha": None, "error": None, "refused": None,
    PARKED_REPLY_KEY: "stage-wait", "waiting": {"blockers": [SIBLING], "deadline": 1789000000},
}


def _run_commit_leg(monkeypatch: pytest.MonkeyPatch, commit: dict) -> dict:
    """The composed in-run-commit script under node, every agent stubbed; the `commit` leg answers `commit`."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    script = handle._script(monkeypatch)
    gate = {
        "arm": "m_plus", "halt": None, "baton": None, "resume_ledger": handle._RESUME, "tshirt": "M",
        "route": "spec-dispatch", "stage_reply": handle.stage_reply(handle.big_manifest(1)),
    }
    cfg = {
        "token": handle._TOKEN, "verify": {"items": handle._MET["items"], "late_rows": []}, "commit": commit,
        "replies": {"gate": gate, "gate-stage": gate}, **handle.readers_cfg(),
    }
    proc = subprocess.run(
        [node, "-"], input=handle._NODE_PROGRAM, capture_output=True, text=True, encoding="utf-8", timeout=60,
        env={**os.environ, "SRC_FILE": handle.payload_file(handle.fill_gate(script, gate)), "CFG": json.dumps(cfg)}, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_the_commit_leg_schema_carries_the_parked_and_waiting_fields() -> None:
    props = ask_compose._COMMIT_SCHEMA["properties"]
    assert PARKED_REPLY_KEY in props and "waiting" in props


def test_a_commit_reply_parked_stage_wait_ends_the_run_parked_not_halted_commit(monkeypatch: pytest.MonkeyPatch, ) -> None:
    out = _run_commit_leg(monkeypatch, _COMMIT_PARK)

    assert "commit" in handle._labels(out)
    halt = out["result"]["halted_by"]
    assert halt["halted"] == HALT_PARKED, halt
    assert halt["halted"] != "commit" and halt["waits_on"] == [SIBLING], halt
    assert SIBLING in halt["reason"] and "stage-wait" in halt["reason"], halt


def test_a_commit_refusal_without_a_park_still_halts_as_commit(monkeypatch: pytest.MonkeyPatch, ) -> None:
    out = _run_commit_leg(monkeypatch, {"committed": False, "sha": None, "error": None, "refused": "verdict-pin-stale"})

    halt = out["result"]["halted_by"]
    assert halt["halted"] == "commit" and halt["refused"] == "verdict-pin-stale", halt
