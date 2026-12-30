"""A held research run keeps notes out of its questions. Re-emission preserves sealed bytes
except for the two generated output paths in asks sealed before workers used absolute paths."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.git.run import run_git
from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops import research_rerun_emit_op as rerun_op
from coordinator_core.ops.dispatch_emit import pipeline_run
from coordinator_core.ops.dispatch_emit.op import _dispatch_emit
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.research_emit import NOTES_HEADING, _slug
from coordinator_core.ops.dispatch_emit.tests import test_cli_research_route as route
from coordinator_core.ops.dispatch_emit.tests import test_research_reemit_held_carry_e2e as carry
from coordinator_core.ops.dispatch_emit.tests.test_cli_research_route import repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_research_reemit_held_carry_e2e import fires  # noqa: F401

pytestmark = pytest.mark.complete

R1 = ("What is X?",)
D4 = ("How does the keeper read a low cross?", "Which telemetry proves the dive timing?")

#: The nine non-question revisions of the 10669c shape, in order.
NINE = (
    "PM goal steering: keep the goal on the shipped build.",
    "Framing: treat the capture set as closed; do not widen it.",
    "PM goal steering: rank findings by player impact.",
    "Constraint: cite only committed telemetry.",
    "Evidence: run 12 already reproduces the drop.",
    "Status: the second capture is still uploading.",
    "Constraint: never restate a hypothesis as a finding;\nit stays a hypothesis.",
    "Operating permission and scope: read-only access to the editor logs is granted.",
    "Recovery steering: if a scout dies, re-run only that scout.",
)
D4_NOTES = (
    "Synthesis steering: lead with the timing result.",
    "Scope correction: unreal assets are out of scope, this is read-only and offline.",
)


def _new_run(reply: dict) -> str:
    return carry._new_run(reply)


def _held(repo: Path, fires: Path, monkeypatch, questions: tuple, notes: tuple) -> tuple[str, str]:  # noqa: F811
    """A sizing, its emitted run with `notes` appended unmarked and held, and the fire journal of its emit."""
    monkeypatch.setattr(route, "_NAME", "2026-10-08-kinds.yaml")
    flags = [f for q in questions for f in ("--research-question", q)]
    sizing = route._write_sizing(repo, "--research-class", "scouts", *flags)
    emit_input = {"from_sizing": sizing, "target_root": repo.as_posix()}
    held = carry._new_run(_dispatch_emit({**emit_input, "session_id": "sess-1"}))
    for body in notes:
        pipeline_run.append_revision(repo, held, body, "pm", "verbatim")
    carry._hold(repo, held)
    carry._journal(fires, "f1", held, emit_input, 1000)
    return sizing, held


def _rerun(repo: Path, held: str, **owner) -> tuple[dict, dict, str]:
    """`(rerun_emit reply, dispatch.emit reply, ask.md text)` of one re-emit of `held`."""
    reply = rerun_op._handler({"run_id": held, **owner}, repo)
    emitted = _dispatch_emit({**reply["params"], "session_id": "sess-1"})
    assert emitted["ok"]
    return reply, emitted, _ask(repo, held).decode("utf-8")


def _ask(repo: Path, run_id: str) -> bytes:
    return (repo / RUN_DIR_ROOT / run_id / "ask.md").read_bytes()


def _seal(repo: Path, held: str) -> dict:
    data = _ask(repo, held)
    path = repo / "sealed-ask.md"
    path.write_bytes(data)
    return {"path": str(path), "sha256": hashlib.sha256(data).hexdigest().upper()}


def _reword(repo: Path, sizing: str, old: str, new: str) -> None:
    path = repo / sizing
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


def _drop_record(repo: Path, run_id: str) -> None:
    path = repo / RUN_DIR_ROOT / f"{run_id}.workflow.mjs.emitted.json"
    receipt = json.loads(path.read_text(encoding="utf-8"))
    del receipt["research_ask"]
    path.write_text(json.dumps(receipt), encoding="utf-8")


#: The D4 ask as sealed by an engine without a notes section; `base` is empty where it named its outputs repo-relative.
OLD_D4_ASK = """Research the thing

Research questions:

1. How does the keeper read a low cross?
2. Which telemetry proves the dive timing?

Output paths: Unless this request names another output path, the run writes its final document to `{base}scratch/warp/{held}/synthesis.md` and its advisory to `{base}scratch/warp/{held}/outputs/advisory.md`.
Requirement coverage: the synthesis closes each row of the `## Requirement coverage` section, keeping its id and revision id, with `evidence: <path#anchor>` or `unresolved gap: <why>`.

## how-does-the-keeper-read-a-low-cross

How does the keeper read a low cross?

## which-telemetry-proves-the-dive-timing

Which telemetry proves the dive timing?

## Requirement coverage

- {held}:revision-1 | {held}:revision-1 | question - | - | finding: pending | gap: no question
- {held}:revision-2 | {held}:revision-2 | question - | - | finding: pending | gap: no question
"""


def _base(repo: Path) -> str:
    return repo.absolute().as_posix() + "/"


def _make_pre_change(repo: Path, held: str, relative: bool = False) -> tuple[Path, dict]:
    """The held D4 run as an earlier engine left it: no format record, a `question -` row per note."""
    ask_path = repo / RUN_DIR_ROOT / held / "ask.md"
    ask_path.write_text(OLD_D4_ASK.format(held=held, base="" if relative else _base(repo)), encoding="utf-8", newline="\n")
    _drop_record(repo, held)
    return ask_path, _seal(repo, held)


def _entry(held: str, n: int, body: str, kind: str = "note") -> str:
    return f"### {held}:revision-{n} ({kind})\n\n{body}\n"


def test_nine_note_revisions_leave_r1_the_only_question_and_reach_the_ask_once_each(repo, fires, monkeypatch) -> None:  # noqa: F811
    _sizing, held = _held(repo, fires, monkeypatch, R1, NINE)

    _reply, _emitted, ask = _rerun(repo, held)

    assert rerun_op.ask_questions(ask) == list(R1)
    for n, body in enumerate(NINE, 1):
        assert ask.count(_entry(held, n, body)) == 1
    for n in (7, 8, 9):
        assert ask.split(NOTES_HEADING)[1].count(f"\n\n{NINE[n - 1]}\n") == 1
    assert "Target:" not in ask


def test_the_d4_shape_keeps_its_two_questions_and_rebuilds_the_sealed_bytes(repo, fires, monkeypatch) -> None:  # noqa: F811
    sizing, held = _held(repo, fires, monkeypatch, D4, D4_NOTES)
    _rerun(repo, held)
    sealed = _seal(repo, held)
    assert rerun_op.ask_questions(_ask(repo, held).decode("utf-8")) == list(D4)

    _reply, _emitted, unchanged = _rerun(repo, held)
    assert unchanged.encode("utf-8") == _ask(repo, held) == Path(sealed["path"]).read_bytes()

    _reword(repo, sizing, D4[0], "How well does the keeper read low crosses?")
    with pytest.raises(CallerFacingValidationError) as refused:
        rerun_op._handler({"run_id": held}, repo)
    assert "question 1: sizing 'How well does the keeper read low crosses?' != ask " in str(refused.value)
    assert "question_source" in str(refused.value)
    sizing_bytes = (repo / sizing).read_bytes()

    reply, emitted, ask = _rerun(repo, held, question_source=sealed)

    assert hashlib.sha256(_ask(repo, held)).hexdigest() == sealed["sha256"].lower()
    assert reply["question_diff"] == emitted["question_diff"] == [
        {"question": 1, "sizing": "How well does the keeper read low crosses?", "ask": D4[0]}
    ]
    assert emitted["ask_matches_source"] is True
    assert (repo / sizing).read_bytes() == sizing_bytes
    for n, body in enumerate(D4_NOTES, 1):
        assert ask.count(_entry(held, n, body)) == 1
    assert "Target:" not in ask


@pytest.mark.parametrize("ref", ["revision-2", "{held}:revision-2"])
def test_only_the_owner_declared_revision_becomes_one_more_question(repo, fires, monkeypatch, ref) -> None:  # noqa: F811
    _sizing, held = _held(repo, fires, monkeypatch, R1, ("keep cell A", "Does cell B hold too?"))
    _reply, _emitted, plain = _rerun(repo, held)
    assert rerun_op.ask_questions(plain) == list(R1)

    reply, _emitted, ask = _rerun(repo, held, revision_kinds={ref.format(held=held): "question"})

    assert reply["params"]["revision_kinds"] == {ref.format(held=held): "question"}
    assert rerun_op.ask_questions(ask) == [*R1, "Does cell B hold too?"]
    assert ask.count(_entry(held, 1, "keep cell A")) == 1

    carry._journal(fires, "f2", held, reply["params"], 2000)
    _reply, _emitted, again = _rerun(repo, held)
    assert again == ask, "a recorded kind map carries through the next re-emit"


def test_a_revision_stamped_question_stays_one_through_the_re_emit(repo, fires, monkeypatch) -> None:  # noqa: F811
    _sizing, held = _held(repo, fires, monkeypatch, R1, ())
    pipeline_run.append_revision(repo, held, "Does cell B hold too?", "pm", "verbatim", revision_kind="question")

    _reply, _emitted, ask = _rerun(repo, held)

    assert rerun_op.ask_questions(ask) == [*R1, "Does cell B hold too?"]


def _anchored_old_ask(ask_path: Path, sealed: dict) -> bytes:
    original = Path(sealed["path"]).read_bytes()
    assert hashlib.sha256(original).hexdigest() == sealed["sha256"].lower()
    [line] = [row for row in original.splitlines(keepends=True) if row.startswith(b"Output paths: ")]
    scratch = ask_path.parent
    assert scratch.is_absolute()
    old = f"`{RUN_DIR_ROOT}/{scratch.name}/".encode()
    assert line.count(old) == 2
    return original.replace(line, line.replace(old, f"`{scratch.as_posix()}/".encode()), 1)


def _check_brief_notes(ask_path: Path, held: str, notes: tuple) -> None:
    brief = (ask_path.parent / "brief.md").read_text(encoding="utf-8")
    entries = [_entry(held, n, body) for n, body in enumerate(notes, 1)]
    assert "\n".join(entries) in brief
    assert all(brief.count(entry) == 1 for entry in entries)


def test_a_pre_change_sealed_ask_changes_only_the_output_paths_line(repo, fires, monkeypatch) -> None:  # noqa: F811
    sizing, held = _held(repo, fires, monkeypatch, D4, D4_NOTES)
    ask_path, sealed = _make_pre_change(repo, held, relative=True)

    direct = _dispatch_emit({"from_sizing": sizing, "target_root": str(repo), "session_id": "sess-1"})
    assert direct["research_ask"]["format"] == "coverage-rows"
    direct_ask = _ask(repo, _new_run(direct)).decode("utf-8")
    assert NOTES_HEADING not in direct_ask and f"- {held}:revision-1 | {held}:revision-1 | question - |" in direct_ask

    for owner in ({}, {"question_source": sealed}):
        reply, emitted, ask = _rerun(repo, held, **owner)
        assert ask_path.read_bytes() == _anchored_old_ask(ask_path, sealed)
        assert rerun_op.ask_questions(ask) == list(D4)
        _check_brief_notes(ask_path, held, D4_NOTES)
        if owner:
            assert reply["question_diff"] == emitted["question_diff"] == []
            assert emitted["ask_matches_source"] is False
        else:
            assert reply["wording_check"] and emitted["wording_check"]


def test_a_sealed_ask_with_absolute_outputs_is_rebuilt_byte_for_byte_with_the_notes_in_the_brief(repo, fires, monkeypatch) -> None:  # noqa: F811
    _sizing, held = _held(repo, fires, monkeypatch, D4, D4_NOTES)
    ask_path, sealed = _make_pre_change(repo, held)

    for owner in ({}, {"question_source": sealed}):
        _reply, emitted, _ask = _rerun(repo, held, **owner)
        assert ask_path.read_bytes() == Path(sealed["path"]).read_bytes()
        _check_brief_notes(ask_path, held, D4_NOTES)
    assert emitted["ask_matches_source"] is True


def test_a_note_newer_than_a_pre_change_ask_keeps_the_old_format(repo, fires, monkeypatch) -> None:  # noqa: F811
    _sizing, held = _held(repo, fires, monkeypatch, D4, D4_NOTES)
    ask_path, sealed = _make_pre_change(repo, held, relative=True)
    later = "Status: the capture finished uploading."
    pipeline_run.append_revision(repo, held, later, "pm", "verbatim")

    reply, emitted, ask = _rerun(repo, held)

    assert emitted["research_ask"]["format"] == "coverage-rows"
    assert reply["wording_check"] and emitted["wording_check"]
    assert rerun_op.ask_questions(ask) == list(D4)
    assert NOTES_HEADING not in ask
    row = f"- {held}:revision-3 | {held}:revision-3 | question - | - | finding: pending | gap: no question\n"
    assert ask_path.read_bytes() == _anchored_old_ask(ask_path, sealed) + row.encode()
    _check_brief_notes(ask_path, held, (*D4_NOTES, later))


def test_a_new_run_keeps_notes_out_of_coverage_and_rebuilds_the_same_bytes(repo, fires, monkeypatch) -> None:  # noqa: F811
    _sizing, held = _held(repo, fires, monkeypatch, D4, D4_NOTES)
    _reply, emitted, first = _rerun(repo, held)
    _reply, _emitted, again = _rerun(repo, held)

    assert emitted["research_ask"]["format"] == "notes-section"
    assert again == first
    assert f"- {held}:revision-" not in first
    for n, body in enumerate(D4_NOTES, 1):
        assert first.count(_entry(held, n, body)) == 1


def test_a_note_added_to_a_live_notes_section_run_matches_the_re_emit_bytes(repo, fires, monkeypatch) -> None:  # noqa: F811
    from coordinator_core.ops.dispatch_emit.requirements_ledger import _record_revision_gap

    _sizing, held = _held(repo, fires, monkeypatch, D4, ())
    for body in D4_NOTES:
        pipeline_run.append_revision(repo, held, body, "pm", "verbatim")
        assert _record_revision_gap(repo, held, body) == []
    live = _ask(repo, held)

    _rerun(repo, held)

    assert _ask(repo, held) == live


def test_a_held_ask_that_differs_from_the_original_wording_is_unfaithful(repo, fires, monkeypatch) -> None:  # noqa: F811
    from coordinator_core.ops.dispatch_emit.pipeline_contract import PipelineEmitRefused

    sizing, held = _held(repo, fires, monkeypatch, D4, ())
    reworded = "How well does the keeper read low crosses?"
    _reword(repo, sizing, D4[0], reworded)
    ask_path = repo / RUN_DIR_ROOT / held / "ask.md"
    ask = ask_path.read_text(encoding="utf-8").replace(D4[0], reworded)
    ask_path.write_text(ask.replace(_slug(D4[0]), _slug(reworded)), encoding="utf-8", newline="\n")
    direct = {"from_sizing": sizing, "target_root": str(repo), "session_id": "sess-1"}

    with pytest.raises(CallerFacingValidationError, match="unfaithful: .*research_ask receipt.*question_source"):
        rerun_op._handler({"run_id": held}, repo)
    with pytest.raises(PipelineEmitRefused, match="unfaithful: .*question_source"):
        _dispatch_emit(dict(direct))

    _drop_record(repo, held)
    assert rerun_op._handler({"run_id": held}, repo)["wording_check"].startswith("cannot be checked")
    emitted = _dispatch_emit(dict(direct))
    assert emitted["wording_check"].startswith("cannot be checked")
    assert "questions" not in emitted["research_ask"]


def test_the_earliest_committed_sizing_is_the_original_wording_of_last_resort(repo, fires, monkeypatch) -> None:  # noqa: F811
    sizing, held = _held(repo, fires, monkeypatch, D4, ())
    for args in (["init", "-q"], ["add", sizing], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "s"]):
        assert run_git(args, cwd=str(repo)).returncode == 0
    _drop_record(repo, held)
    assert rerun_op._handler({"run_id": held}, repo)["wording_check"] == "matches the earliest committed sizing"

    reworded = "How well does the keeper read low crosses?"
    _reword(repo, sizing, D4[0], reworded)
    ask_path = repo / RUN_DIR_ROOT / held / "ask.md"
    ask = ask_path.read_text(encoding="utf-8").replace(D4[0], reworded)
    ask_path.write_text(ask.replace(_slug(D4[0]), _slug(reworded)), encoding="utf-8", newline="\n")

    with pytest.raises(CallerFacingValidationError, match="unfaithful: .*earliest committed sizing"):
        rerun_op._handler({"run_id": held}, repo)


def test_an_unfinished_unheld_run_is_checked_and_a_first_emit_is_not(repo, fires, monkeypatch) -> None:  # noqa: F811
    from coordinator_core.ops.dispatch_emit.pipeline_contract import PipelineEmitRefused

    monkeypatch.setattr(route, "_NAME", "2026-10-08-unfinished.yaml")
    sizing = route._write_sizing(repo, "--research-class", "scouts", "--research-question", D4[0])
    direct = {"from_sizing": sizing, "target_root": str(repo), "session_id": "sess-1"}
    first = _dispatch_emit(dict(direct))
    assert first["ok"] and "wording_check" not in first
    _reword(repo, sizing, D4[0], "How well does the keeper read low crosses?")

    with pytest.raises(PipelineEmitRefused, match="question_source"):
        _dispatch_emit(dict(direct))


@pytest.mark.parametrize("named", [False, True], ids=["no_scratch_dir", "scratch_dir"])
@pytest.mark.parametrize("state", ["halted", "held", "unfinished"])
def test_direct_emit_refuses_a_reworded_sizing_without_question_source(repo, fires, monkeypatch, state, named) -> None:  # noqa: F811
    from coordinator_core.ops.dispatch_emit.pipeline_contract import PipelineEmitRefused

    monkeypatch.setattr(route, "_NAME", "2026-10-08-direct.yaml")
    sizing = route._write_sizing(
        repo, "--research-class", "scouts", "--research-question", D4[0], "--research-question", D4[1]
    )
    emit_input = {"from_sizing": sizing, "target_root": str(repo), "session_id": "sess-1"}
    run_id = _new_run(_dispatch_emit(dict(emit_input)))
    if state == "halted":
        pipeline_run.mark_halted(repo, run_id, "belt")
    elif state == "held":
        carry._hold(repo, run_id)
    if named:
        emit_input["scratch_dir"] = f"{RUN_DIR_ROOT}/{run_id}"
    sealed = _seal(repo, run_id)
    reworded = "How well does the keeper read low crosses?"
    _reword(repo, sizing, D4[0], reworded)

    with pytest.raises(PipelineEmitRefused) as refused:
        _dispatch_emit(dict(emit_input))
    for text in (reworded, D4[0], "question_source"):
        assert text in str(refused.value)

    emitted = _dispatch_emit({**emit_input, "question_source": sealed})
    assert emitted["question_diff"] == [{"question": 1, "sizing": reworded, "ask": D4[0]}]
    new_run = run_id if named else _new_run(emitted)
    assert rerun_op.ask_questions(_ask(repo, new_run).decode("utf-8")) == list(D4)


def test_a_skipped_question_is_not_read_as_a_wording_difference(repo, fires, monkeypatch) -> None:  # noqa: F811
    _sizing, held = _held(repo, fires, monkeypatch, D4, ())
    (repo / RUN_DIR_ROOT / held / "ask.md").write_text(
        f"ask\n\n## which-telemetry-proves-the-dive-timing\n\n{D4[1]}\n\n"
        f"## Not researched\n\n- {D4[0]} (not researched: live host skipped: r)\n",
        encoding="utf-8", newline="\n",
    )

    assert rerun_op._handler({"run_id": held}, repo)["ok"]


def test_bad_owner_inputs_are_refused(repo, fires, monkeypatch) -> None:  # noqa: F811
    sizing, held = _held(repo, fires, monkeypatch, R1, ("keep cell A",))
    _rerun(repo, held)
    sealed = _seal(repo, held)

    def refuse(match: str, **owner) -> None:
        with pytest.raises(CallerFacingValidationError, match=match):
            rerun_op._handler({"run_id": held, **owner}, repo)

    refuse("unknown revision id 'revision-7'", revision_kinds={"revision-7": "question"})
    refuse("'idea' is not one of", revision_kinds={"revision-1": "idea"})
    refuse("sha256 mismatch", question_source={**sealed, "sha256": "0" * 64})
    refuse("full 64-hex", question_source={**sealed, "sha256": sealed["sha256"][:12]})
    refuse("cannot be read", question_source={**sealed, "path": "absent.md"})
    (repo / "empty.md").write_bytes(b"no sections\n")
    refuse("holds no question section", question_source={
        "path": "empty.md", "sha256": hashlib.sha256(b"no sections\n").hexdigest(),
    })
    from coordinator_core.ops.dispatch_emit.pipeline_contract import PipelineEmitRefused

    def refuse_emit(match: str, source: dict) -> None:
        with pytest.raises(PipelineEmitRefused, match=match):
            _dispatch_emit({
                "from_sizing": sizing, "target_root": str(repo), "session_id": "sess-1", "question_source": source,
            })

    refuse_emit("sha256 mismatch", {**sealed, "sha256": "0" * 64})
    promoted = b"## what-is-x\n\nWhat is X?\n\n## keep-cell-a\n\nkeep cell A\n"
    (repo / "promoted.md").write_bytes(promoted)
    refuse_emit("extra question", {"path": "promoted.md", "sha256": hashlib.sha256(promoted).hexdigest()})


@pytest.mark.parametrize("question", [
    "one\n\n## not a question\n\ntwo",
    "Target practice: how far?",
])
def test_question_text_round_trips_byte_for_byte_through_the_ask(tmp_path, question) -> None:
    from coordinator_core.ops.dispatch_emit import research_emit

    for mode in ("split", "combine"):
        rel = research_emit.write_ask(tmp_path, mode, "ask", [question, "second?"], mode, notes=[
            {"id": "n1", "kind": "note", "text": "a note"},
        ])
        assert rerun_op.ask_questions((tmp_path / rel).read_text(encoding="utf-8")) == [question, "second?"]


def test_a_question_joined_to_the_last_of_a_full_set_re_emits_unchanged(repo, fires, monkeypatch) -> None:  # noqa: F811
    asked = tuple(f"What does stage {n} read?" for n in range(1, 9))
    sizing, held = _held(repo, fires, monkeypatch, asked, ())
    added = "Does cell B hold too?"
    pipeline_run.append_revision(repo, held, added, "pm", "verbatim", revision_kind="question")
    _reply, _emitted, first = _rerun(repo, held)
    assert first.count(added) == 2, "once in the preamble, once in question 8's section"

    _reply, _emitted, again = _rerun(repo, held)
    assert again == first

    sealed = _seal(repo, held)
    _reword(repo, sizing, asked[7], "What might stage eight read?")
    reply, emitted, sourced = _rerun(repo, held, question_source=sealed)
    assert sourced == first
    assert emitted["ask_matches_source"] is True
    assert reply["question_diff"] == emitted["question_diff"] == [
        {"question": 8, "sizing": "What might stage eight read?", "ask": asked[7]}
    ]


@pytest.mark.parametrize("reuse", [True, False], ids=["another_run", "plain_dir"])
def test_a_first_emit_ignores_another_sizings_ask_in_its_scratch_dir(repo, monkeypatch, reuse) -> None:  # noqa: F811
    monkeypatch.setattr(route, "_NAME", "2026-10-08-other.yaml")
    other = route._write_sizing(repo, "--research-class", "scouts", "--research-question", "What was old?")
    old_run = _new_run(_dispatch_emit({"from_sizing": other, "target_root": str(repo), "session_id": "sess-1"}))
    monkeypatch.setattr(route, "_NAME", "2026-10-08-first.yaml")
    sizing = route._write_sizing(repo, "--research-class", "scouts", "--research-question", D4[0])
    scratch = f"{RUN_DIR_ROOT}/{old_run}" if reuse else "scratch/reused"
    path = repo / scratch / "ask.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("ask\n\n## what-was-old\n\nWhat was old?\n", encoding="utf-8")

    emitted = _dispatch_emit({
        "from_sizing": sizing, "target_root": str(repo), "session_id": "sess-1", "scratch_dir": scratch,
    })

    assert emitted["ok"] and "wording_check" not in emitted


def test_a_numbered_list_inside_a_combined_question_re_emits_unchanged(repo, fires, monkeypatch) -> None:  # noqa: F811
    listed = "Which of these holds?\n2. the cache\n3. the pool"
    monkeypatch.setattr(route, "_NAME", "2026-10-08-listed.yaml")
    sizing = route._write_sizing(
        repo, "--research-class", "scouts", "--research-question", listed, "--research-question", D4[0],
        "--research-question-mode", "combine",
    )
    direct = {"from_sizing": sizing, "target_root": str(repo), "session_id": "sess-1"}
    first = _new_run(_dispatch_emit(dict(direct)))
    sealed = _seal(repo, first)

    assert _dispatch_emit(dict(direct))["ok"]
    emitted = _dispatch_emit({**direct, "question_source": sealed})
    assert emitted["question_diff"] == []


def test_question_source_accepts_the_ask_of_a_run_that_skipped_a_question(repo, fires, monkeypatch) -> None:  # noqa: F811
    from coordinator_core.ops.dispatch_emit import research_emit

    live = "live host question"
    monkeypatch.setattr(research_emit._live_host, "is_live_host_text", lambda text: live in str(text))
    asked = (D4[0], f"{live}: which build runs?", D4[1])
    sizing, held = _held(repo, fires, monkeypatch, asked, ())
    assert rerun_op.ask_questions(_ask(repo, held).decode("utf-8")) == list(D4)
    _rerun(repo, held)
    sealed = _seal(repo, held)
    _reword(repo, sizing, D4[1], "What telemetry shows dive timing?")

    reply, emitted, _text = _rerun(repo, held, question_source=sealed)

    assert reply["question_diff"] == emitted["question_diff"] == [
        {"question": 3, "sizing": "What telemetry shows dive timing?", "ask": D4[1]}
    ]
    assert emitted["ask_matches_source"] is True


def test_a_sizing_that_gained_a_question_still_re_emits(repo, fires, monkeypatch) -> None:  # noqa: F811
    sizing, held = _held(repo, fires, monkeypatch, R1, ())
    path = repo / sizing
    text = path.read_text(encoding="utf-8")
    assert text.count(f"  - {R1[0]}\n") == 1
    path.write_text(text.replace(f"  - {R1[0]}\n", f"  - {R1[0]}\n  - {D4[0]}\n"), encoding="utf-8")
    assert rerun_op._handler({"run_id": held}, repo)["ok"]


def test_a_joined_revision_turned_back_into_a_note_re_emits(repo, fires, monkeypatch) -> None:  # noqa: F811
    asked = tuple(f"What does stage {n} read?" for n in range(1, 9))
    _sizing, held = _held(repo, fires, monkeypatch, asked, ("Does cell B hold too?",))
    _rerun(repo, held, revision_kinds={"revision-1": "question"})

    _reply, _emitted, ask = _rerun(repo, held, revision_kinds={"revision-1": "note"})

    assert rerun_op.ask_questions(ask) == list(asked)
    assert ask.count(_entry(held, 1, "Does cell B hold too?")) == 1


def test_a_sealed_ask_stays_usable_after_one_more_question_revision(repo, fires, monkeypatch) -> None:  # noqa: F811
    asked = tuple(f"What does stage {n} read?" for n in range(1, 8))
    _sizing, held = _held(repo, fires, monkeypatch, asked, ())
    for body in ("Does cell A hold?", "Does cell B hold?"):
        pipeline_run.append_revision(repo, held, body, "pm", "verbatim", revision_kind="question")
    _reply, _emitted, first = _rerun(repo, held)
    assert rerun_op.ask_questions(first) == [*asked, "Does cell A hold?; Does cell B hold?"]
    sealed = _seal(repo, held)
    pipeline_run.append_revision(repo, held, "Does cell C hold?", "pm", "verbatim", revision_kind="question")

    _reply, _emitted, ask = _rerun(repo, held, question_source=sealed)

    assert rerun_op.ask_questions(ask) == [*asked, "Does cell A hold?; Does cell B hold?; Does cell C hold?"]


def test_a_cut_that_looks_like_a_joined_requirement_is_still_a_rewording() -> None:
    ask = "ask\n\n## measure-latency-and-memory\n\nMeasure latency; and memory\n"
    assert rerun_op.reworded_questions(["Measure latency"], ask, joined={"and memory"})
