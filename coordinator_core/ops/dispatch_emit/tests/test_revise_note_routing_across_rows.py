"""A revise note reaches every row whose footprint it touches; an out-of-footprint PARTIAL remainder never blocks its owner."""

from __future__ import annotations

import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit

pytestmark = [
    pytest.mark.skipif(shutil.which("node") is None, reason="node evaluates the composed JS"),
    pytest.mark.spawns_process,
]

ABSENCE = "pkg/module_absence.py"
PROOF = "pkg/module_pico_proof.py"
OTHER = "pkg/unrelated.py"
NOTE = (
    "Fix the guard in module_absence.py first. Then add the proof leg to module_pico_proof.py. "
    "Both parts are binding."
)


def _node(js: str):
    out = subprocess.run(
        ["node", "-e", js], capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(out.stdout)


def _checklists(notes, manifest_rows, staged=False):
    script = ask_compose._revise_checklist_js(notes, [], notes_staged=staged)
    end = script.index("  };", script.index("const _reviseChecklist")) + len("  };")
    js = (
        f"const _manifest = {json.dumps({'rows': manifest_rows})};\n{script[script.index('  const _reviseNoteItems'):end]}\n"
        "console.log(JSON.stringify(_manifest.rows.map((r) => _reviseChecklist(r))));"
    )
    return _node(js)


def _note(text=NOTE):
    return {"id": "N1", "note": text, "at": "t", "run": "run-1", "retracted": None}


ROWS = [
    {"id": "C1", "writes": [ABSENCE]},
    {"id": "C3", "writes": [PROOF]},
    {"id": "C5", "writes": [PROOF]},
    {"id": "C9", "writes": [OTHER]},
]


def test_one_note_touching_two_rows_footprints_reaches_both_with_its_own_slice():
    c1, c3, c5, c9 = _checklists([_note()], ROWS)
    assert "module_absence.py" in c1 and "module_pico_proof.py" not in c1
    for text in (c3, c5):
        assert "module_pico_proof.py" in text and "module_absence.py" not in text
    assert "Both parts are binding." in c1 and "Both parts are binding." in c3


def test_a_row_outside_every_named_footprint_gets_only_the_pathless_sentences():
    *_, c9 = _checklists([_note()], ROWS)
    assert "module_absence.py" not in c9 and "module_pico_proof.py" not in c9
    assert "Both parts are binding." in c9


def test_a_note_naming_no_row_footprint_path_goes_whole_to_every_row():
    text = "Rework the docs in nowhere/elsewhere.md and keep going."
    prompts = _checklists([_note(text)], ROWS)
    assert all(text in p for p in prompts)


def test_a_row_without_footprint_data_keeps_the_whole_note():
    prompts = _checklists([_note()], [{"id": "A"}, *ROWS])
    assert NOTE in prompts[0]


def test_a_staged_note_still_reaches_the_owner_rows_only_with_their_paths():
    c1, c3, c5, c9 = _checklists([_note()], ROWS, staged=True)
    assert "naming module_absence.py" in c1
    assert "naming module_pico_proof.py" in c3 and "naming module_pico_proof.py" in c5
    assert "N1" not in c9
    assert NOTE not in c1 + c3 + c5 + c9


def _owner_rows(rows):
    objs = [SimpleNamespace(id=i, writes=w, writes_under=(), body="") for i, w in rows.items()]
    return emit.owner_seed_with_footprints(objs, {})


def _dep_blocker(reply: str, owners: dict):
    """`_depBlocker` of the production row helper, run in node against one dependency reply for row C3."""
    helper = emit._run_row_helper_js(owner_rows=owners)
    js = (
        "(async () => {\n"
        "  let _halted = null; let _manifest = {rows: []}; const log = () => {};\n"
        f"{helper}\n"
        "  const dep = Promise.resolve(null); _rowIdOf.set(dep, 'C1');\n"
        f"  const reply = {json.dumps(reply)};\n"
        "  console.log(JSON.stringify(await _depBlocker([dep], [reply], 'C3')));\n"
        "})();"
    )
    return _node(js)


OWNERS = {"C1": [ABSENCE], "C3": [PROOF], "C5": [PROOF]}


def test_a_partial_whose_only_remainder_is_another_rows_footprint_releases_its_dependents():
    reply = f"PARTIAL: C1\nNot done:\n- {PROOF} still needs the proof leg\n- pkg/module_pico_proof.py wiring\n"
    assert _dep_blocker(reply, _owner_rows(OWNERS)) is None


def test_a_partial_with_a_remainder_in_its_own_footprint_still_blocks():
    reply = f"PARTIAL: C1\nNot done:\n- {ABSENCE} guard unfinished\n- {PROOF} proof leg\n"
    assert _dep_blocker(reply, _owner_rows(OWNERS)) == "C1"


def test_a_partial_whose_remainder_names_no_path_still_blocks():
    assert _dep_blocker("PARTIAL: C1\nNot done: the tests\n", _owner_rows(OWNERS)) == "C1"


def test_a_partial_whose_remainder_no_row_owns_still_blocks():
    reply = f"PARTIAL: C1\nNot done:\n- {OTHER} nobody owns this\n"
    assert _dep_blocker(reply, _owner_rows(OWNERS)) == "C1"


def test_a_blocked_reply_never_releases_through_the_remainder_rule():
    reply = f"BLOCKED: C1\nNot done:\n- {PROOF} proof leg\n"
    assert _dep_blocker(reply, _owner_rows(OWNERS)) == "C1"
