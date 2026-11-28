"""Coverage of DoE hooks.json by `hooks.*` ops: every entry maps to an op `hook-run` can serve."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core import hooks as hooks_pkg
from coordinator_core import ipc
from coordinator_core.deny_registry import GUARD_DENY_CLASS
from coordinator_core.ops._registry_map import OP_MODULE_MAP, resolves

HOOKS_DIR = Path(hooks_pkg.__file__).resolve().parent
MAP = json.loads((HOOKS_DIR / "hooks_json_op_map.json").read_text(encoding="utf-8"))
ROWS: list[dict] = MAP["rows"]
NAMES = [
    line.strip()
    for line in (HOOKS_DIR / "hooks_json_op_map.txt").read_text(encoding="utf-8").splitlines()
    if line.strip() and not line.startswith("#")
]

DOOR_SCRIPT = "door_launch.py"
PENDING = {"exists", "port"}
TERMINAL = {"verified", "ported", "door-confirmed"}
RAW_STATUSES = {"exists", "port", "verified", "ported"}
RAW_ROWS = [r for r in ROWS if r["script"] != DOOR_SCRIPT]
DOOR_ROWS = [r for r in ROWS if r["script"] == DOOR_SCRIPT]
RAW_OPS = sorted({r["op"] for r in RAW_ROWS})
ALL_OP_ROWS = {r["op"]: r for r in ROWS}


@pytest.fixture(scope="module", autouse=True)
def _all_hooks_registered() -> None:
    hooks_pkg._eager_import_all()


def _op_status(op: str) -> str:
    raw = {r["status"] for r in RAW_ROWS if r["op"] == op}
    statuses = raw or {r["status"] for r in ROWS if r["op"] == op}
    assert len(statuses) == 1, f"{op} carries divergent statuses {sorted(statuses)}"
    return statuses.pop()


def test_map_rows_are_well_formed() -> None:
    for r in ROWS:
        assert set(r) == {"event", "matcher", "script", "op", "status", "deny_key", "row"}, r
        assert r["op"].startswith("hooks."), r
        assert r["row"].startswith("C") and r["row"][1:].isdigit(), r
        assert r["matcher"] is None or isinstance(r["matcher"], str), r


def test_every_raw_python_entry_is_mapped() -> None:
    assert len(RAW_ROWS) == 46
    assert len(RAW_OPS) == 44


def test_op_names_follow_script_names() -> None:
    for r in RAW_ROWS:
        assert r["script"].endswith(".py"), r
        assert r["op"] == "hooks." + r["script"][:-3].replace("-", "_"), r


def test_statuses_match_entry_kind() -> None:
    for r in RAW_ROWS:
        assert r["status"] in RAW_STATUSES, r
    for r in DOOR_ROWS:
        assert r["status"] == "door-confirmed", r


def test_txt_lists_the_unique_raw_ops_exactly() -> None:
    assert NAMES == RAW_OPS
    assert len(set(NAMES)) == 44


@pytest.mark.parametrize("op", sorted(ALL_OP_ROWS))
def test_converted_op_is_registered_resolvable_and_eager_listed(op: str) -> None:
    status = _op_status(op)
    if status == "port":
        pytest.skip(f"{op} awaits its port")
    assert op in ipc._REGISTRY, f"{op} is not registered after _eager_import_all"
    assert resolves(op), f"{op} is not resolvable through OP_MODULE_MAP"
    module = OP_MODULE_MAP[op]
    if status in TERMINAL:
        assert module in hooks_pkg._EAGER_HOOK_MODULES, f"{module} missing from _EAGER_HOOK_MODULES"
    assert ipc._REGISTRY[op].__module__ == module


def test_deny_keys_are_deny_registry_keys() -> None:
    for r in ROWS:
        if r["deny_key"] is not None:
            assert r["deny_key"] in GUARD_DENY_CLASS, r


def test_door_entries_reach_registered_ops() -> None:
    for r in DOOR_ROWS:
        assert r["op"] in ipc._REGISTRY, r


@pytest.mark.xfail(strict=False, reason="red until every raw entry is verified or ported")
def test_every_raw_entry_is_converted() -> None:
    pending = sorted(r["op"] for r in RAW_ROWS if r["status"] in PENDING)
    assert not pending, pending
