"""dispatch.restore_stage_ancestry: retained ancestry, store recovery, refusals, registration."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_stage_receipt, nested_run_contract, reply_sidecar, stage_ancestry
from coordinator_core.ops.dispatch_emit import stage_ancestry_restore_op as op

RUN = "run-x1"


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _record(root):
    rec = root / "state" / "warp" / RUN
    rec.mkdir(parents=True)
    (rec / "run.json").write_text("{}")
    return rec


def _receipt(rec, manifest: bytes) -> bytes:
    handle = {"path": f"state/warp/{RUN}/manifest.json", "sha256": _sha(manifest), "bytes": len(manifest)}
    ask_stage_receipt.write(rec, "digest-old", handle)
    return (rec / "stage-receipt.json").read_bytes()


OLD = reply_sidecar.canonical_json({"rows": [{"id": "C1"}, {"id": "C6"}]}).encode("ascii")
NEW = reply_sidecar.canonical_json({"rows": [{"id": "C1"}, {"id": "C6"}, {"id": "X"}]}).encode("ascii")
OLD_RUN_STAGE = b'{"stage": "staged", "fire_id": null, "marker": "old"}\n'


def test_retained_ancestry_restores_all_three_files_byte_identically(tmp_path):
    rec = _record(tmp_path)
    (rec / "manifest.json").write_bytes(OLD)
    old_receipt = _receipt(rec, OLD)
    (rec / "run-stage.json").write_bytes(OLD_RUN_STAGE)
    stage_ancestry.retain(rec, stage_ancestry.snapshot(rec))
    (rec / "manifest.json").write_bytes(NEW)
    (rec / "run-stage.json").write_bytes(b'{"stage": "staged", "marker": "new"}\n')
    _receipt(rec, NEW)

    reply = op.restore_ancestry(tmp_path, {"run_id": RUN, "manifest_sha": _sha(OLD)[:12]})

    assert reply["ok"] is True
    assert (reply["source"], reply["run_stage"], reply["receipt_matches_manifest"]) == ("retained", "restored", True)
    assert (rec / "manifest.json").read_bytes() == OLD
    assert (rec / "run-stage.json").read_bytes() == OLD_RUN_STAGE
    assert (rec / "stage-receipt.json").read_bytes() == old_receipt


def test_no_ancestry_recovers_manifest_from_reader_store_and_rebuilds_run_stage(tmp_path):
    rec = _record(tmp_path)
    (rec / "manifest.json").write_bytes(NEW)
    (rec / "run-stage.json").write_bytes(b'{"stage": "staged", "marker": "new"}\n')
    _receipt(rec, OLD)  # the receipt still pins OLD, as on FIFA's run
    reader = tmp_path / reply_sidecar.reader_rel(_sha(OLD))
    reader.parent.mkdir(parents=True)
    reader.write_text(reply_sidecar.reader_script(OLD.decode("ascii")), encoding="ascii")

    reply = op.restore_ancestry(tmp_path, {"run_id": RUN})

    assert reply["ok"] is True
    assert (reply["source"], reply["run_stage"], reply["receipt_matches_manifest"]) == ("reader", "rebuilt", True)
    assert reply["manifest_sha256"] == _sha(OLD)
    assert (rec / "manifest.json").read_bytes() == OLD
    assert json.loads((rec / "run-stage.json").read_text())["stage"] == "staged"


def test_no_ancestry_recovers_manifest_from_spill_file(tmp_path):
    rec = _record(tmp_path)
    (rec / "manifest.json").write_bytes(NEW)
    _receipt(rec, OLD)
    spill = tmp_path / "scratch" / "warp" / f"{RUN}.staged-{_sha(OLD)}.spill.json"
    spill.parent.mkdir(parents=True)
    spill.write_bytes(OLD)

    reply = op.restore_ancestry(tmp_path, {"run_id": RUN, "manifest_sha": _sha(OLD)[:12]})

    assert (reply["ok"], reply["source"]) == (True, "spill")
    assert (rec / "manifest.json").read_bytes() == OLD


def test_no_ancestry_recovers_manifest_from_staged_twin(tmp_path):
    rec = _record(tmp_path)
    (rec / "manifest.json").write_bytes(NEW)
    _receipt(rec, OLD)
    twin = tmp_path / nested_run_contract.staged_twin_rel(RUN, _sha(OLD))
    twin.parent.mkdir(parents=True)
    twin.write_text("const _STAGED_INLINE = " + json.dumps({"text": OLD.decode("ascii")}) + ";\n", encoding="utf-8")

    reply = op.restore_ancestry(tmp_path, {"run_id": RUN})

    assert (reply["ok"], reply["source"]) == (True, "twin")
    assert (rec / "manifest.json").read_bytes() == OLD


def test_stores_are_read_by_exact_name_and_never_listed(tmp_path, monkeypatch):
    rec = _record(tmp_path)
    (rec / "manifest.json").write_bytes(NEW)
    _receipt(rec, OLD)
    sibling = tmp_path / "scratch" / "warp" / f"other-run.staged-{_sha(OLD)}.spill.json"
    sibling.parent.mkdir(parents=True)
    sibling.write_bytes(OLD)
    spill = tmp_path / nested_run_contract.staged_spill_rel(RUN, _sha(OLD))
    spill.write_bytes(OLD)
    for name in ("glob", "rglob", "iterdir"):
        monkeypatch.setattr(Path, name, lambda *a, **k: pytest.fail("a store folder was listed"))

    reply = op.restore_ancestry(tmp_path, {"run_id": RUN, "manifest_sha": _sha(OLD)[:12]})

    assert (reply["ok"], reply["source"]) == (True, "spill")


def test_a_run_whose_receipt_is_absent_refuses_before_any_store_is_read(tmp_path, monkeypatch):
    rec = _record(tmp_path)
    (rec / "manifest.json").write_bytes(NEW)
    spill = tmp_path / nested_run_contract.staged_spill_rel(RUN, _sha(OLD))
    spill.parent.mkdir(parents=True)
    spill.write_bytes(OLD)
    monkeypatch.setattr(op, "_store_manifest", lambda *a, **k: pytest.fail("a store was read"))

    reply = op.restore_ancestry(tmp_path, {"run_id": RUN, "manifest_sha": _sha(OLD)[:12]})

    assert reply["ok"] is False and "does not pin" in reply["refusal"] and _sha(OLD)[:12] in reply["refusal"]
    assert (rec / "manifest.json").read_bytes() == NEW


def test_a_pin_that_does_not_start_with_the_prefix_refuses_before_any_store_is_read(tmp_path, monkeypatch):
    rec = _record(tmp_path)
    (rec / "manifest.json").write_bytes(NEW)
    _receipt(rec, NEW)
    monkeypatch.setattr(op, "_store_manifest", lambda *a, **k: pytest.fail("a store was read"))

    reply = op.restore_ancestry(tmp_path, {"run_id": RUN, "manifest_sha": _sha(OLD)[:12]})

    assert reply["ok"] is False and "does not pin" in reply["refusal"] and _sha(OLD)[:12] in reply["refusal"]


def test_missing_bytes_refuse_naming_the_sha_and_change_nothing(tmp_path):
    rec = _record(tmp_path)
    (rec / "manifest.json").write_bytes(NEW)
    receipt = _receipt(rec, OLD)

    reply = op.restore_ancestry(tmp_path, {"run_id": RUN})

    assert reply["ok"] is False
    assert _sha(OLD)[:12] in reply["refusal"]
    assert (rec / "manifest.json").read_bytes() == NEW
    assert (rec / "stage-receipt.json").read_bytes() == receipt
    assert not (rec / "run-stage.json").exists()


def test_store_manifest_the_receipt_does_not_pin_is_refused(tmp_path):
    rec = _record(tmp_path)
    (rec / "manifest.json").write_bytes(NEW)
    _receipt(rec, NEW)
    reader = tmp_path / reply_sidecar.reader_rel(_sha(OLD))
    reader.parent.mkdir(parents=True)
    reader.write_text(reply_sidecar.reader_script(OLD.decode("ascii")), encoding="ascii")

    reply = op.restore_ancestry(tmp_path, {"run_id": RUN, "manifest_sha": _sha(OLD)[:12]})

    assert reply["ok"] is False and "does not pin" in reply["refusal"]
    assert (rec / "manifest.json").read_bytes() == NEW


def test_a_store_file_whose_bytes_do_not_hash_to_the_prefix_is_never_used(tmp_path):
    rec = _record(tmp_path)
    (rec / "manifest.json").write_bytes(NEW)
    _receipt(rec, OLD)
    reader = tmp_path / reply_sidecar.reader_rel(_sha(OLD))
    reader.parent.mkdir(parents=True)
    reader.write_text(reply_sidecar.reader_script("tampered"), encoding="ascii")

    reply = op.restore_ancestry(tmp_path, {"run_id": RUN})

    assert reply["ok"] is False
    assert (rec / "manifest.json").read_bytes() == NEW


def test_bad_params_refuse(tmp_path):
    _record(tmp_path)
    assert op.restore_ancestry(tmp_path, {"run_id": "../x"})["ok"] is False
    assert op.restore_ancestry(tmp_path, {"run_id": "absent-run"})["ok"] is False
    assert op.restore_ancestry(tmp_path, {"run_id": RUN, "manifest_sha": "zz"})["ok"] is False


def test_op_is_registered_and_mutating():
    from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    assert OP_MODULE_MAP["dispatch.restore_stage_ancestry"].endswith("stage_ancestry_restore_op")
    assert OP_CLASSIFICATION["dispatch.restore_stage_ancestry"] is OpClass.MUTATING
