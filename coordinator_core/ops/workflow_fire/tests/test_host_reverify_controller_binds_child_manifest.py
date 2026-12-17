"""A host reverify fired under a controller ask id measures the child run that holds the manifest."""

import json

from coordinator_core.ops.workflow_fire import headless

CONTROLLER = "ask-20261217T164021-daed15"
CHILD = "warp-2026-12-17-sync-machine-a-and-offer-help-f56566-20261217T164100-52e4d4"


def test_a_controller_owner_resolves_the_lineage_child_holding_the_manifest(tmp_path, monkeypatch):
    warp = tmp_path / "state" / "warp"
    (warp / CONTROLLER).mkdir(parents=True)
    (warp / CONTROLLER / "run.json").write_text(json.dumps({"resumed_from": CHILD}), encoding="utf-8")
    (warp / CHILD).mkdir(parents=True)
    (warp / CHILD / "manifest.json").write_text("{}", encoding="utf-8")
    (tmp_path / "test_x.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    seen = {}
    monkeypatch.setattr(headless, "_invoke_source", lambda *_a: {"inventories": [{"edited": ["module.py"], "owned": ["test_x.py"]}]})
    monkeypatch.setattr(headless, "_check_run_base", lambda root, run_dir, run_id, *_a: seen.update(check=(run_dir.name, run_id)))
    monkeypatch.setattr(headless, "_record_measured_rev", lambda manifest, root, run_id, *_a: seen.update(rev=run_id) or ("a" * 40, None))
    monkeypatch.setattr(headless, "_run_pinned_test_leg", lambda *_a, **k: seen.update(pin=k) or (0, {
        "tests_run": 1, "status_after": "pass", "own_tree": {"at": "a" * 40}}))
    result = headless._reverify_test_leg(
        {"run_key": CHILD, "slice_prefixes": ["prep"], "base": "b" * 40, "verify_scope_targets": {}},
        str(tmp_path), tmp_path / "ops", 30, run_id=CONTROLLER,
    )
    assert not result.get("reverify_error"), result
    assert seen["check"] == (CHILD, CHILD) and seen["rev"] == CHILD and seen["pin"]["run_id"] == CHILD
