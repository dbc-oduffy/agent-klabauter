"""The 865282 and 612e96 over-cap ask-compose fixtures: a review-heavy refire composed unhoisted at the runner cap.

`compose_fixture` runs the production `ask_compose.compose_ask_script` over a synthetic size-L plan
(`_size_l_plan.build_size_l_plan`) with a refire's carried notes and prior run ids plus `reviewers` required
reviewers, and reports the outcome as an `Outcome`. `result_row` renders it as the probe's one JSON line:
`{fixture, bytes, under_cap, parts, dropped, over_cap_refusal?}`. A compose that refuses reports the refusal's
byte count; one that returns reports its parent script plus every phase child found in the sink.
"""

from __future__ import annotations

import os
import re
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator, Optional

RUNNER_CAP = 524288
SPLIT_CAP = 400_000
CHILD_PATH = re.compile(r"(?:^|/)phases/[^/]+\.phase-[0-9a-f]{64}\.workflow\.mjs$")
SPILL_SUFFIX = "; after spill tier"
REFIRE_NOTES = 4
REFIRE_PRIOR_RUNS = 4
NOTE_WORDS = 100
_BYTES = re.compile(r": (\d+) bytes")


@dataclass(frozen=True)
class OvercapFixture:
    """One halted-run shape: ``reviewers`` required reviewers on a refire; ``base_bytes`` is the byte count the halted run's refusal reported."""

    name: str
    reviewers: int
    base_bytes: int


FIXTURES = (
    OvercapFixture("865282", reviewers=44, base_bytes=603470),
    OvercapFixture("612e96", reviewers=32, base_bytes=592265),
)


@dataclass
class Outcome:
    """What one fixture compose returned: ``script`` None and ``refusal`` set when it refused.

    ``inputs`` are the staged prompt names, reviewer ids and note ids that must survive; ``reference`` is the
    cap-lifted compose's sink those staged names come from."""

    fixture: OvercapFixture
    script: Optional[str]
    sink: dict
    refusal: Optional[str]
    bytes: int
    inputs: dict[str, list[str]] = field(default_factory=dict)
    reference: dict = field(default_factory=dict)
    cap: int = RUNNER_CAP

    @property
    def children(self) -> dict[str, str]:
        """Sink entries keyed by a phase-child path."""
        return {k: v for k, v in self.sink.items() if CHILD_PATH.search(k)}


def reviewer_ids(count: int) -> list[str]:
    """``count`` pairwise distinct `plugin:agent` required-reviewer types."""
    return [f"plug{i}:rev{i}" for i in range(count)]


def carried_notes(count: int) -> list[dict]:
    """``count`` live carried revise notes, pairwise distinct, in the shape `run_notes.entries` gives."""
    return [
        {
            "id": f"N{i + 1}", "note": f"Note {i}: " + " ".join(f"w{(i * 7919 + j * 104729) % 99991}" for j in range(NOTE_WORDS)),
            "at": "2026-11-25T21:00:09Z", "run": f"probe-run-{i % 4}", "retracted": None,
        }
        for i in range(count)
    ]


def prior_run_ids(count: int) -> tuple[str, ...]:
    """``count`` prior run ids a refire carries."""
    return tuple(f"warp-2026-11-24-probe-run-{i}-20261125T0000{i:02d}-aaaaaa" for i in range(count))


@contextmanager
def _production_inputs(plugin_root: str, cap: int) -> Iterator[None]:
    """Hoisting off, the plugin root set and the runner cap at ``cap``, all restored on exit."""
    from coordinator_core.ops.dispatch_emit import emit, prompt_fragments

    old_hoist, old_cap = prompt_fragments.HOIST_ENABLED, emit._WORKFLOW_SCRIPT_BYTE_CAP
    old_env = os.environ.get("CLAUDE_PLUGIN_ROOT")
    prompt_fragments.HOIST_ENABLED = False
    emit._WORKFLOW_SCRIPT_BYTE_CAP = cap
    os.environ["CLAUDE_PLUGIN_ROOT"] = plugin_root
    try:
        yield
    finally:
        prompt_fragments.HOIST_ENABLED, emit._WORKFLOW_SCRIPT_BYTE_CAP = old_hoist, old_cap
        if old_env is None:
            os.environ.pop("CLAUDE_PLUGIN_ROOT", None)
        else:
            os.environ["CLAUDE_PLUGIN_ROOT"] = old_env


def _compose(fixture: OvercapFixture, root: Path, run_id: str, plugin_root: str, cap: int, sink: dict) -> str:
    from coordinator_core.ops.dispatch_emit import ask_compose, ask_plan_blitz, ask_roadmap
    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs
    from coordinator_core.ops.dispatch_emit.tests._size_l_plan import SIZING_REL

    fragment, schemas = _load_review_inputs("plan")
    with _production_inputs(plugin_root, cap):
        return ask_compose.compose_ask_script(
            repo_root=root.as_posix(), prompt=None, sizing_rel=SIZING_REL, run_id=run_id, session_id=None,
            script_path="scratch/warp/x.mjs", staged_out=sink, in_run_commit=True, resume_script=True,
            carried_notes=carried_notes(REFIRE_NOTES), prior_run_ids=prior_run_ids(REFIRE_PRIOR_RUNS),
            restore_evicted_run=True, required_reviewers=reviewer_ids(fixture.reviewers),
            plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(plugin_root),
            roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(plugin_root),
            review_roster_fragment=fragment, review_stage_schemas=schemas,
        )


def _build_root(tmp: Path) -> tuple[Path, str]:
    from coordinator_core.ops.dispatch_emit.tests._size_l_plan import build_size_l_plan

    root, _plan_rel, run_id = build_size_l_plan(tmp, rows=14, plan_bytes=20_000, live_tokens=0)
    return root, run_id


def fixture_inputs(fixture: OvercapFixture, reference_sink: dict) -> dict[str, list[str]]:
    """The inputs that must survive any tier: staged prompt names, reviewer ids, carried note ids."""
    return {
        "staged": sorted(reference_sink),
        "reviewer": reviewer_ids(fixture.reviewers),
        "note": [n["id"] for n in carried_notes(REFIRE_NOTES)],
    }


def compose_fixture(fixture: OvercapFixture, plugin_root: str, cap: int = RUNNER_CAP) -> Outcome:
    """Compose ``fixture`` at runner cap ``cap`` under a tmp dir; a refusal is reported, never raised.

    The staged-prompt names come from a second compose with the cap lifted, so `dropped` can name every body
    the production compose was meant to carry."""
    from coordinator_core.ops.dispatch_emit.ask_compose import AskComposeRefused
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script

    with tempfile.TemporaryDirectory(prefix="overcap-5d1c33-") as tmp:
        root, run_id = _build_root(Path(tmp))
        reference: dict = {}
        _compose(fixture, root, run_id, plugin_root, 10**9, reference)
        inputs = fixture_inputs(fixture, reference)
        sink: dict = {}
        try:
            script = _compose(fixture, root, run_id, plugin_root, cap, sink)
        except AskComposeRefused as exc:
            found = _BYTES.search(str(exc))
            return Outcome(fixture, None, {}, str(exc), int(found.group(1)) if found else 0, inputs, reference, cap)
        return Outcome(fixture, script, sink, None, len(deliver_script(script).encode("utf-8")), inputs, reference, cap)


_JS_ESCAPE = re.compile(r"\\(.)", re.S)
_JS_ESCAPES = {"n": "\n", "t": "\t", "r": "\r"}
_JS_JOIN = re.compile(r"['\"]\s*\+\s*['\"]")


def _unescaped(code: str) -> str:
    """``code`` with each JS string escape decoded, so an inlined literal reads as the prompt text it carries."""
    return _JS_JOIN.sub("", _JS_ESCAPE.sub(lambda m: _JS_ESCAPES.get(m.group(1), m.group(1)), code))


_JS_LITERAL = re.compile(r"'((?:[^'\\\n]|\\.)*)'")
_COVER_MAX_BODY = 400


def _covered(body: str, code: str, staged: Iterable[str] = ()) -> bool:
    """Whether ``body`` is the concatenation of string literals spelled in ``code`` and of ``staged`` bodies: the form a hoisted
    fragment, or a literal run staged up to another boundary, leaves a short staged body in."""
    pool = {_JS_ESCAPE.sub(lambda m: _JS_ESCAPES.get(m.group(1), m.group(1)), m.group(1)) for m in _JS_LITERAL.finditer(code)}
    pool.update(s for s in staged if isinstance(s, str) and 0 < len(s) <= _COVER_MAX_BODY)
    pieces = [p for p in pool if len(p) >= 2 or (p and not p.isalnum())]
    if not body or len(body) > _COVER_MAX_BODY:
        return False
    reach = [False] * (len(body) + 1)
    reach[0] = True
    for lit in pool:  # a body's first piece may be the tail of a longer literal, its last piece the head of one
        for k in range(2, min(len(lit), len(body)) + 1):
            if body.startswith(lit[-k:]):
                reach[k] = True
    for i in range(len(body)):
        if reach[i]:
            for piece in pieces:
                if body.startswith(piece, i):
                    reach[i + len(piece)] = True
    return reach[-1] or any(reach[i] and any(lit.startswith(body[i:]) for lit in pool) for i in range(1, len(body) - 1))


def _cut_at_a_sentence(body: str, code: str, staged: list[str]) -> bool:
    """Whether ``body`` was cut once at a sentence end: one part in a staged file, the other in the script beside the value it belongs to."""
    cuts = [m.end() for m in re.finditer(r"[.:;]\s+|\n", body) if m.end() < len(body)]
    return any(
        (any(body[:i] in s for s in staged) and body[i:] in code) or (body[:i] in code and any(body[i:] in s for s in staged))
        for i in cuts
    )


def dropped(outcome: Outcome) -> list[str]:
    """The ``kind:name`` of every fixture input absent from the parent, the children and the sink.

    A staged prompt is present when its name keys the sink or its body text sits in a script or a sink value; a
    reviewer id or note is present as a substring of a script or of a staged value."""
    code = (outcome.script or "") + "\n".join(outcome.children.values())
    staged = [str(v) for v in outcome.sink.values()]
    present = code + "\n" + _unescaped(code) + "\n" + "\n".join(staged)
    read = [v for k, v in outcome.sink.items() if k in code]
    missing: list[str] = []
    for name in outcome.inputs["staged"]:
        body = outcome.reference[name]
        if name not in outcome.sink and not (isinstance(body, str) and body and (
            body in present or _covered(body, code, read) or _cut_at_a_sentence(body, _unescaped(code), staged)
        )):
            missing.append(f"staged:{name}")
    missing += [f"reviewer:{r}" for r in outcome.inputs["reviewer"] if r not in present]
    heads = {n["id"]: " ".join(n["note"].split(" ", 2)[:2]) for n in carried_notes(REFIRE_NOTES)}
    missing += [f"note:{i}" for i in outcome.inputs["note"] if heads[i] not in present]
    return missing


def result_row(outcome: Outcome) -> dict:
    """The probe's JSON line: `{fixture, bytes, under_cap, parts, dropped, over_cap_refusal?}`.

    `under_cap` holds when the compose returned, its delivered parent is within the cap the fixture was composed at
    and every phase child is within `ASK_CHILD_CEILING_BYTES`; `parts` is the parent plus its children (0 for a refusal)."""
    from coordinator_core.ops.dispatch_emit.ask_phase_children import ASK_CHILD_CEILING_BYTES

    child_sizes = [len(t.encode("utf-8")) for t in outcome.children.values()]
    row = {
        "fixture": outcome.fixture.name,
        "bytes": outcome.bytes,
        "under_cap": outcome.script is not None
        and outcome.bytes <= outcome.cap
        and all(n <= ASK_CHILD_CEILING_BYTES for n in child_sizes),
        "parts": 0 if outcome.script is None else 1 + len(child_sizes),
        "dropped": dropped(outcome),
    }
    if outcome.refusal is not None:
        row["over_cap_refusal"] = outcome.refusal
    return row
