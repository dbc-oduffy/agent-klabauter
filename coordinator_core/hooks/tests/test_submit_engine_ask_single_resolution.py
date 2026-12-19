"""A submit resolves the halted run of its sizing once: the hook's "none found" reaches the op in the params, and the op does not look the halted run up again."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask import _Emit, _payload, _repo
from coordinator_core.ops.dispatch_emit import halted_run

pytestmark = pytest.mark.complete

SIZING_REL = "state/sizings/2026-12-08-single.yaml"


def _world(tmp_path: Path) -> Path:
    root = _repo(tmp_path)
    (root / "state" / "sizings").mkdir(parents=True)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "interaction_mode": "pm", "deliverable_id": "dlv-single-9e891e",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-12-08", "mode": "pm"}},
    }
    (root / SIZING_REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return root


def test_the_hook_passes_none_found_to_the_emit(tmp_path):
    root = _world(tmp_path)
    emit = _Emit()
    mod.evaluate(_payload(root, {"sizing": SIZING_REL}), emit=emit)
    assert emit.calls and emit.calls[0][0].get("halted_resolved") == "none"


def test_the_hook_passes_no_answer_when_a_halted_run_was_found(tmp_path, monkeypatch):
    root = _world(tmp_path)
    monkeypatch.setattr(halted_run, "halted_run_to_resume", lambda *a, **k: "warp-2026-12-08-single-20261208T100000-aaaaaa")
    emit = _Emit()
    mod.evaluate(_payload(root, {"sizing": SIZING_REL}), emit=emit)
    assert all(params.get("halted_resolved") != "none" for params, _root in emit.calls)


def test_the_op_looks_nothing_up_when_the_hook_found_none_and_does_when_it_passed_no_answer(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import op

    root = _world(tmp_path)
    seen: list = []
    for name in ("preferred_halted_run", "halted_run_for", "halted_ask_run_for"):
        real = getattr(halted_run, name)
        monkeypatch.setattr(halted_run, name, lambda *a, _n=name, _r=real, **k: (None if k.get("ignore_superseded") else seen.append(_n)) or _r(*a, **k))
    from coordinator_core.ops.dispatch_emit import requirements_ledger

    def stop(*a, **k):
        raise RuntimeError("stop after the halted-run lookups")

    monkeypatch.setattr(requirements_ledger, "route_from_lineage", stop)
    base = {"sizing_path": SIZING_REL}
    for params, expect_lookups in (({**base, "halted_resolved": "none"}, False), (dict(base), True)):
        seen.clear()
        try:
            op._dispatch_emit(dict(params), root)
        except Exception:  # noqa: BLE001 - the dry emit may refuse on the fixture; the lookups already ran or did not
            pass
        assert bool(seen) is expect_lookups, (params, seen)
