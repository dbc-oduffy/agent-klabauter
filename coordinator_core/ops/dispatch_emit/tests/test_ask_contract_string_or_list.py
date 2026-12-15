"""A string-valued list field yields one sizing-assemble argument; a list yields one per item."""

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract as ac


def _fields(**research_extra):
    research = {"class": "c"}
    research.update(research_extra)
    return {
        "tshirt": "S", "intent": "i", "name": "n", "premise_provenance": "p",
        "premise_evidence": "e", "exit_criterion": "x", "research": research,
    }


def _argv(fields):
    return ac.scout_assemble_argv(fields, write_path="w.json", run_id="r")


def test_string_fields_yield_one_argument_each():
    fields = _fields(sources="web", questions="q?", targets="t", seeds="s", question_targets="qt")
    fields["scout_evidence"] = "one note"
    argv = _argv(fields)
    for flag, value in (
        ("--research-source", "web"), ("--research-question", "q?"),
        ("--research-target", "t"), ("--research-seed", "s"),
        ("--research-question-target", "qt"), ("--scout-evidence", "one note"),
    ):
        assert argv.count(flag) == 1
        assert argv[argv.index(flag) + 1] == value


def test_list_fields_still_yield_one_argument_per_item():
    fields = _fields(sources=["a", "b", "c"], questions=["q1", "q2"])
    fields["scout_evidence"] = ["n1", "n2"]
    argv = _argv(fields)
    assert argv.count("--research-source") == 3
    assert argv.count("--research-question") == 2
    assert argv.count("--scout-evidence") == 2


@pytest.mark.parametrize("empty", [None, "", [], "   "])
def test_empty_values_yield_no_evidence_argument(empty):
    fields = _fields(sources=empty)
    fields["scout_evidence"] = empty
    argv = _argv(fields)
    assert "--scout-evidence" not in argv
    if empty in (None, "", []):
        assert "--research-source" not in argv


def test_js_text_does_not_assume_an_array():
    js = ac.research_assemble_flags_js("s", "q") + ac._s_evidence_flags_js("s", "q")
    assert "Array.isArray" not in js
    assert "[].concat(" in js


@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
def test_js_mirror_matches_python_for_string_and_list():
    expr = ac.research_assemble_flags_js("s", "String")
    for research, py_count in (({"class": "c", "sources": "web"}, 1),
                               ({"class": "c", "sources": ["a", "b"]}, 2)):
        code = f"var s={{research:{json.dumps(research)}}}; console.log(''{expr});"
        out = subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        assert out.count("--research-source") == py_count
