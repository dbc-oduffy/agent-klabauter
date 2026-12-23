"""The process-load source register covers the before reading and names a fix and a stop for every source."""

from __future__ import annotations

import ast
import fnmatch
import json
from pathlib import Path

import pytest

from coordinator_core.benchmarks import process_load
from coordinator_core.benchmarks import process_load_workload as workload

_ROOT = Path(__file__).resolve().parents[3]
_BEFORE = process_load.BUDGET_PATH.with_name("process-load-before.json")
_FIELDS = ("root_cause", "design_fix", "owner", "proof", "recurrence_stop", "fix_ref")


def _entries():
    register = process_load.load_register()
    assert register, "register missing or unreadable"
    return register["entries"]


def test_every_censused_kind_matches_an_entry():
    before = json.loads(_BEFORE.read_text(encoding="utf-8"))
    kinds = {k["kind"] for reading in (before, before["control"]) for k in reading["kinds"]}
    globs = [g for entry in _entries() for g in entry["kinds"]]
    assert sorted(k for k in kinds if not any(fnmatch.fnmatchcase(k, g) for g in globs)) == []


def test_no_entry_catches_everything():
    assert [e["id"] for e in _entries() if not e["kinds"] or "*" in e["kinds"]] == []


@pytest.mark.parametrize("field", _FIELDS)
def test_every_entry_fills_the_field(field):
    assert [e["id"] for e in _entries() if not str(e.get(field) or "").strip()] == []


_STOP_RULE = (
    "a recurrence_stop (or each item of a list) is a unit in CHEAP_UNITS, `external: <owner>` with fix_ref "
    "OUTSIDE-REACH, or a test file whose module constant PROCESS_LOAD_STOP_FOR maps the entry id to a test in "
    "that file that puts the source back and sees the check fail"
)


def _marked_test(path: Path, entry_id: str) -> bool:
    body = ast.parse(path.read_text(encoding="utf-8")).body
    tests = {n.name for n in body if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")}
    for node in body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "PROCESS_LOAD_STOP_FOR" for t in node.targets):
            return ast.literal_eval(node.value).get(entry_id) in tests
    return False


def _holds(entry: dict, root: Path = _ROOT) -> bool:
    stop = entry["recurrence_stop"]
    stops = stop if isinstance(stop, list) else [stop]

    def one(item: str) -> bool:
        if item.startswith("external: "):
            return entry["fix_ref"] == "OUTSIDE-REACH"
        if item in workload.CHEAP_UNITS:
            return True
        path = root / item
        is_test_file = path.name.startswith("test_") and path.suffix == ".py" and path.is_file()
        return is_test_file and _marked_test(path, entry["id"])

    return bool(stops) and all(one(item) for item in stops)


def test_every_recurrence_stop_can_go_red_for_its_source():
    assert [e["id"] for e in _entries() if not _holds(e)] == [], _STOP_RULE


@pytest.mark.parametrize("stop", ["pytest-git", "coordinator_core/group_em/tests/test_watch.py"])
def test_a_stop_that_cannot_go_red_is_rejected(stop):
    assert not _holds({"id": "polling-watches-and-waiters", "recurrence_stop": stop, "fix_ref": "x"}), _STOP_RULE


@pytest.mark.parametrize("marker, held", [
    ('{"e": "test_real"}', True),
    ('{"e": "test_missing"}', False),
    ('{"other": "test_real"}', False),
])
def test_the_marker_must_name_a_test_in_the_file(marker, held, tmp_path):
    (tmp_path / "test_stop.py").write_text(
        f"PROCESS_LOAD_STOP_FOR = {marker}\n\ndef test_real():\n    pass\n", encoding="utf-8")
    assert _holds({"id": "e", "recurrence_stop": "test_stop.py", "fix_ref": "x"}, tmp_path) is held
    both = {"id": "e", "recurrence_stop": ["shell", "test_stop.py"], "fix_ref": "x"}
    assert _holds(both, tmp_path) is held


def test_no_source_is_unowned():
    assert [e["id"] for e in _entries() if e["fix_ref"] == "UNOWNED"] == []


_ATTRIBUTED = ("polling-watches-and-waiters", "cli-and-background-jobs", "test-and-script-runs-outside-budget")


def test_the_attributed_entries_keep_their_flag():
    flagged = {e["id"] for e in _entries() if e.get("attribute_parents")}
    assert set(_ATTRIBUTED) <= flagged


def test_no_attributed_entry_is_left_open():
    flagged = [e for e in _entries() if e.get("attribute_parents")]
    assert [e["id"] for e in flagged if e["root_cause"].startswith("unproven:")] == []
    assert [e["id"] for e in flagged if e["design_fix"].startswith("undecided:")] == []
    assert [e["id"] for e in flagged if e["fix_ref"].startswith("UNOWNED")] == []


def test_every_other_caller_names_an_owner_and_a_change():
    rows = [row for e in _entries() if e.get("attribute_parents") for row in e["other_callers"]]
    assert [r for r in rows if not all(str(r.get(f) or "").strip() for f in ("caller", "owner", "needed_change"))] == []
