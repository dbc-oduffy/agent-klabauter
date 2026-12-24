"""The spill tier never puts a file pointer inside a sentence that a runtime value belongs to, read on the script as delivered."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script
from coordinator_core.ops.dispatch_emit.compose_size_probe import compose_roadmap_in_run
from coordinator_core.warm.caller_context import resolve_caller_context

_LEDGER = "/state/warp/run-1/requirements.md at the start of this stage. " + "It holds every requirement of the run. " * 8


@pytest.fixture
def spill():
    tokens = [(v, v.set(True)) for v in (ask_compose._DEGRADED, ask_compose._SPILL)]
    yield
    for var, token in tokens:
        var.reset(token)


def test_a_path_that_continues_a_value_stays_inline_to_its_sentence_end(spill) -> None:
    a, b = ask_compose._residual_window(_LEDGER, True, False)
    assert _LEDGER[:a] == "/state/warp/run-1/requirements.md at the start of this stage. " and b == len(_LEDGER)


def test_an_unfinished_last_sentence_stays_inline_and_a_label_does_not(spill) -> None:
    prose = "Keep every ruling in the plan as written. " * 8
    a, b = ask_compose._residual_window(prose + "Requirements ledger: read ", False, True)
    assert (prose + "Requirements ledger: read ")[b:] == "read " and a == 0
    labelled = prose + "The only paths you may edit: "
    assert ask_compose._residual_window(labelled, False, True) == (0, len(labelled))


def test_the_merge_pass_leaves_a_continuing_literal_outside(spill) -> None:
    sink = {"p-1": "First body. ", "p-2": "Second body. "}
    staged: list[str] = []

    def stager(_name: str, text: str) -> str:
        staged.append(text)
        return "_readStagedPrompt('p-9')"

    script = "const x = (ROOT + '/state/a.md now. ' + _readStagedPrompt('p-1') + _readStagedPrompt('p-2') + 'read ' + ROOT);"
    out = ask_compose._merge_staged_read_chains(script, sink, stager)
    assert staged == ["First body. Second body. "]
    assert out == "const x = (ROOT + '/state/a.md now. ' + _readStagedPrompt('p-9') + 'read ' + ROOT);"


# The caller context is resolved at import: the per-test fixtures switch the plugin root off.
@pytest.fixture(scope="module")
def delivered() -> tuple[str, dict[str, str]]:
    sink: dict[str, str] = {}
    script = compose_roadmap_in_run(str(Path(__file__).resolve().parents[4]), staged_out=sink)
    return deliver_script(script), sink


@pytest.mark.skipif(not resolve_caller_context().plugin_root, reason="the installed roadmap texts are unreachable")
def test_no_delivered_pointer_opens_mid_sentence_after_a_value(delivered) -> None:
    script, sink = delivered
    after_value = re.findall(r"[\w$)\]]\s*\+\s*[\w$]+\('(p-[0-9a-f]+)'\)", script)
    assert len(after_value) > 10
    assert [k for k in after_value if re.match(r"\s*[/.,;:)\]}]", sink[k])] == []
    assert [k for k, body in sink.items() if body.startswith("/")] == []
