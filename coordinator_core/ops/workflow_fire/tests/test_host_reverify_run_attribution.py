"""The host reverify leg admits the inventory run_key of a same-halt continuation lineage (Pico fire ccfd45a5)."""

import json

from coordinator_core.ops.workflow_fire import headless

SIZING = "state/sizings/2026-12/2026-12-12-resume-pickup-baton-live-service-543bdf.yaml"
PREDECESSOR = "warp-2026-12-12-resume-pickup-baton-live-service-543bdf-20261212T123030-1d2321"
OWNER = "warp-2026-12-12-resume-pickup-baton-live-service-543bdf-20261212T132257-75cdc5"
SUCCESSOR = "warp-2026-12-12-resume-pickup-baton-live-service-543bdf-20261213T000610-ea8df5"
FOREIGN = "warp-2026-12-12-other-work-aaaaaa-20261213T000610-bbbbbb"


def _seed(tmp_path):
    for run_id, resumed_from in ((PREDECESSOR, None), (OWNER, PREDECESSOR), (SUCCESSOR, OWNER)):
        run_dir = tmp_path / "state" / "warp" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "manifest.json").write_text("{}", encoding="utf-8")
        record = {"sizing_rel": SIZING}
        if resumed_from:
            record["resumed_from"] = resumed_from
        (run_dir / "run.json").write_text(json.dumps(record), encoding="utf-8")
    (tmp_path / "test_x.py").write_text("def test_x():\n    pass\n", encoding="utf-8")


def _reverify(tmp_path, monkeypatch, owner, run_key):
    _seed(tmp_path)
    inventory = {"inventories": [{"edited": ["module.py"], "owned": ["test_x.py"]}]}
    monkeypatch.setattr(headless, "_invoke_source", lambda *_a: inventory)
    monkeypatch.setattr(headless, "_check_run_base", lambda *_a: None)
    monkeypatch.setattr(headless, "_record_measured_rev", lambda *_a: ("a" * 40, None))
    monkeypatch.setattr(headless, "_run_pinned_test_leg", lambda *_a, **_k: (0, {
        "tests_run": 1, "status_after": "pass", "own_tree": {"at": "a" * 40}}))
    return headless._reverify_test_leg(
        {"run_key": run_key, "slice_prefixes": ["prep"], "base": "b" * 40, "verify_scope_targets": {}},
        str(tmp_path), tmp_path / "ops", 30, run_id=owner,
    )


def test_a_halt_fix_continuation_owner_reads_the_inventory_of_its_successor_run_key(tmp_path, monkeypatch):
    result = _reverify(tmp_path, monkeypatch, OWNER, SUCCESSOR)
    assert result["tests_run"] == 1 and result["status_before"] == "pass", result
    assert not result.get("reverify_error"), result


def test_the_successor_owner_reads_the_inventory_of_its_resumed_from_run_key(tmp_path, monkeypatch):
    result = _reverify(tmp_path, monkeypatch, SUCCESSOR, OWNER)
    assert result["tests_run"] == 1 and not result.get("reverify_error"), result


def test_a_run_key_outside_the_halt_lineage_is_still_refused(tmp_path, monkeypatch):
    result = _reverify(tmp_path, monkeypatch, OWNER, FOREIGN)
    assert result["tests_run"] == 0
    assert "review inventory belongs to a different run" in result["reverify_error"]
