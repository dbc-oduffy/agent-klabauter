"""The terminal ledger gate lets a recovery-withheld chunk's unmet row pass, only when recovery.json backs it."""

from __future__ import annotations

import json

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ledger_recovery as lr
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import terminal_commit as tc
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from pathlib import Path

RUN = "ask-20261023T000000-abc123"
REL = "state/sizings/2026-10-23-recovery.yaml"
VERDICT = {"items": [{"id": "R1", "status": "not_met", "withheld_by": "C7", "remaining": ["x"]}]}


def _build(tmp_path: Path, *, pm_anchor: bool) -> tuple[Path, Path]:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    doc = {
        "schema": "sizing-object", "intent": "x", "estimate": {"tshirt": "S", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
    }
    doc["pm_verbatims"] = [{"turn": 1, "text": "deliver sizing.intake_mint in the engine"}]
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, RUN)
    rl.bind(tmp_path, RUN, REL)
    if not pm_anchor:
        sizing = tmp_path / REL
        sizing.write_text(
            sizing.read_text(encoding="utf-8").replace("anchor: pm_verbatims", "anchor: plan-row:R1"), encoding="utf-8"
        )
    return tmp_path, tmp_path / RECORD_DIR_ROOT / RUN


@pytest.fixture
def run(tmp_path: Path) -> tuple[Path, Path]:
    return _build(tmp_path, pm_anchor=False)


@pytest.fixture
def pm_run(tmp_path: Path) -> tuple[Path, Path]:
    return _build(tmp_path, pm_anchor=True)


def _record(run_dir, **entry) -> None:
    (run_dir / lr.RECOVERY_RECORD_FILE).write_text(
        json.dumps({"chunks": {"C7": entry}}), encoding="utf-8"
    )


def _gate(run, withheld=("C7",)):
    return tc._ledger_gate(run[0], run[1], VERDICT, recovery_withheld=list(withheld))


def test_exhausted_at_cap_passes_and_trailer_carries_reason(run) -> None:
    _record(run[1], status="exhausted", attempts=2, last_reason="test still red")
    refusal, _, open_rows = _gate(run)
    assert refusal is None
    assert open_rows == [{"id": "R1", "reason": "recovery-no-progress-held (2 attempts): test still red"}]


def test_held_and_blocked_pass_with_their_reasons(run) -> None:
    _record(run[1], status="held", attempts=0, last_reason="not staged")
    assert _gate(run)[2][0]["reason"] == "recovery-held: not staged"
    _record(run[1], status="blocked", attempts=1, last_reason="needs other path")
    assert _gate(run)[2][0]["reason"] == "recovery-fix-blocked (1 attempts): needs other path"


@pytest.mark.parametrize("entry", [
    {"status": "exhausted", "attempts": 0, "last_reason": "x"},
    {"status": "fixed", "attempts": 1, "last_reason": ""},
])
def test_unbacked_param_refuses(run, entry) -> None:
    _record(run[1], **entry)
    assert _gate(run)[0]["refused"] == "recovery-withheld-unbacked"


def test_missing_record_refuses_and_param_absent_still_fails_the_row(run) -> None:
    refused = _gate(run)[0]
    assert refused["refused"] == "recovery-withheld-unbacked"
    assert "workflow.revise" in refused["error"] and "drop them from the param" not in refused["error"]
    refusal = tc._ledger_gate(run[0], run[1], VERDICT)[0]
    assert refusal["refused"] == "ledger-unmet"


_ENGINE_ENTRY = {"rows": ["R1"], "attempts": 2, "status": "exhausted", "last_reason": "still red"}


def test_engine_record_backs_a_withheld_chunk_the_record_leg_never_wrote(run) -> None:
    assert not (run[1] / lr.RECOVERY_RECORD_FILE).exists()
    assert _gate(run)[0]["refused"] == "recovery-withheld-unbacked"
    assert lr.persist_engine_record(run[1], ["C7"], {"C7": _ENGINE_ENTRY}) == ["C7"]
    refusal = _gate(run)[0]
    assert (refusal or {}).get("refused") != "recovery-withheld-unbacked"
    assert tc._recovery_withheld_reasons(run[1], ["C7"]) == (
        {"C7": "recovery-no-progress-held (2 attempts): still red"}, [],
    )


def test_engine_record_keeps_what_the_file_already_holds(run) -> None:
    _record(run[1], status="held", attempts=0, last_reason="not staged")
    assert lr.persist_engine_record(run[1], ["C7"], {"C7": _ENGINE_ENTRY}) == []
    assert json.loads((run[1] / lr.RECOVERY_RECORD_FILE).read_text("utf-8"))["chunks"]["C7"]["status"] == "held"


@pytest.mark.parametrize("record", [None, {}, {"C9": _ENGINE_ENTRY}, {"C7": {**_ENGINE_ENTRY, "status": "fixed"}}, "x"])
def test_a_hand_built_withhold_with_no_engine_entry_is_still_refused(run, record) -> None:
    assert lr.persist_engine_record(run[1], ["C7"], record) == []
    assert _gate(run)[0]["refused"] == "recovery-withheld-unbacked"


def test_a_record_entry_for_an_unwithheld_chunk_is_not_persisted(run) -> None:
    assert lr.persist_engine_record(run[1], ["C7"], {"C7": _ENGINE_ENTRY, "C9": _ENGINE_ENTRY}) == ["C7"]
    assert set(json.loads((run[1] / lr.RECOVERY_RECORD_FILE).read_text("utf-8"))["chunks"]) == {"C7"}


_REMNANT = {"status": "exhausted", "attempts": 2, "paths": ["a.py"]}


def test_full_record_with_no_withheld_ids_persists_chunks_and_remnant(run) -> None:
    record = {"cap": 3, "chunks": {"C7": _ENGINE_ENTRY, "C8": {"status": "fixed", "attempts": 1}}, "remnant": _REMNANT}
    assert lr.persist_engine_record(run[1], [], record) == ["C7", "C8"]
    doc = json.loads((run[1] / lr.RECOVERY_RECORD_FILE).read_text("utf-8"))
    assert set(doc["chunks"]) == {"C7", "C8"}
    assert doc["remnant"] == _REMNANT
    assert "cap" not in doc
    assert _gate(run)[0] is None or _gate(run)[0].get("refused") != "recovery-withheld-unbacked"


def test_full_record_keeps_disk_chunks_and_other_keys_but_sets_remnant(run) -> None:
    path = run[1] / lr.RECOVERY_RECORD_FILE
    path.write_text(json.dumps({
        "cap": 5, "extra": 1, "chunks": {"C7": {"status": "held", "attempts": 0}}, "remnant": {"status": "old"},
    }), encoding="utf-8")
    assert lr.persist_engine_record(run[1], [], {"chunks": {"C7": _ENGINE_ENTRY}, "remnant": _REMNANT}) == []
    doc = json.loads(path.read_text("utf-8"))
    assert doc["chunks"]["C7"]["status"] == "held"
    assert doc["remnant"] == _REMNANT
    assert (doc["cap"], doc["extra"]) == (5, 1)


def test_full_record_refuses_a_chunk_entry_with_no_known_status(run) -> None:
    record = {"chunks": {"C7": {"attempts": 1}, "C8": {"status": "bogus"}, "C9": {"status": "fixed", "attempts": 1}}}
    assert lr.persist_engine_record(run[1], [], record) == ["C9"]
    doc = json.loads((run[1] / lr.RECOVERY_RECORD_FILE).read_text("utf-8"))
    assert set(doc["chunks"]) == {"C9"}


def test_full_record_without_remnant_or_new_chunks_writes_nothing(run) -> None:
    assert lr.persist_engine_record(run[1], [], {"cap": 2, "chunks": {}}) == []
    assert not (run[1] / lr.RECOVERY_RECORD_FILE).exists()


def test_param_is_a_declared_field() -> None:
    assert any(f.name == lr.RECOVERY_RECORD_PARAM for f in tc._PARAM_FIELDS)
    assert any(f.name == lr.RECOVERY_WITHHELD_PARAM for f in tc._PARAM_FIELDS)
    assert tc._recovery_withheld_param({"recovery_withheld": ["C7", 3]}) == ["C7"]


def test_a_recovery_withheld_row_the_pm_asked_for_still_fails_the_gate(pm_run) -> None:
    _record(pm_run[1], status="exhausted", attempts=2, last_reason="test still red")
    refusal, _, _ = _gate(pm_run)
    assert refusal["refused"] == "ledger-unmet"
