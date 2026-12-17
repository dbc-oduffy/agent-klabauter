"""A run whose refire timed out after flipping its halt marker to `resumed`, with no fire registered (the 156c86
shape), is admitted by `dispatch.reemit` with its launcher's own reserved id; a foreign or live one is refused."""

from __future__ import annotations

import json

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import halted_run, op
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.ask_fanout_contract import parent_record_rel
from coordinator_core.ops.dispatch_emit.tests.test_refire_inherits_halted_base import (  # noqa: F401
    BASE,
    REL,
    WARP,
    _halt,
    composed,
    repo,
)

PARENT = "ask-parent-20261016T120000-cccccc"
SLICE = "ask-20261016T120001-dddddd"
OTHER = "warp-2026-10-16-other-sizing-20260101T000000-eeeeee"


def _reserve_other(repo):
    doc = yaml.safe_load((repo / REL).read_text(encoding="utf-8"))
    doc["em_analysis"] = {"ask_parent": f"{PARENT} {SLICE}"}
    (repo / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    (repo / parent_record_rel(PARENT)).parent.mkdir(parents=True)
    (repo / parent_record_rel(PARENT)).write_text("{}\n", encoding="utf-8")


def _resumed(repo, run_id=WARP):
    _halt(repo, run_id, BASE)
    assert halted_run.mark_resumed(record_dir(repo, run_id))


def _reemit(repo, run_id):
    from coordinator_core.ipc import get_op_handler, resolve_op_repo_key

    params = {"ask": True, "sizing_path": REL, "reserved_run_id": run_id}
    path = repo / "scratch" / "child-params.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(params), encoding="utf-8")
    handler = get_op_handler("dispatch.reemit")
    return handler({"params_file": path.as_posix()}, resolve_op_repo_key("dispatch.reemit", repo))


def test_a_resumed_unfired_run_is_admitted_through_reemit(repo, composed):  # noqa: F811
    _reserve_other(repo)
    _resumed(repo)
    out = _reemit(repo, WARP)
    assert out["ok"] is True, out
    assert out["run_id"] == WARP


def test_a_foreign_reserved_id_is_still_refused(repo, composed):  # noqa: F811
    _reserve_other(repo)
    _resumed(repo)
    with pytest.raises(ValueError, match="is not the run"):
        _reemit(repo, OTHER)


def test_a_resumed_run_with_a_live_fire_is_still_refused(repo, composed, monkeypatch):  # noqa: F811
    _reserve_other(repo)
    _resumed(repo)
    monkeypatch.setattr(halted_run, "fire_live", lambda *_a, **_k: True)
    with pytest.raises(ValueError, match="is not the run"):
        _reemit(repo, WARP)


def test_a_resumed_run_of_another_sizing_is_refused(repo, composed):  # noqa: F811
    _reserve_other(repo)
    _resumed(repo)
    marker = record_dir(repo, WARP) / halted_run.HALTED_FILE
    data = json.loads(marker.read_text(encoding="utf-8"))
    data["sizing_rel"] = "state/sizings/2026-10-16-elsewhere.yaml"
    marker.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="is not the run"):
        op._reserved_run(repo, WARP, yaml.safe_load((repo / REL).read_text(encoding="utf-8")), REL)
