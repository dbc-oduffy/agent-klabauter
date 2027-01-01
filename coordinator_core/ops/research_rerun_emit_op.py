"""coordinator_core.ops.research_rerun_emit_op -- op "research.rerun_emit": the dispatch.emit call that re-runs a halted or held research run.

Purpose: `research.close` replays the `rerun_emit` baked into a run's script at emit time, so a run emitted
under an older engine keeps that engine's form. This op recomputes the call under the running engine through
`_cadence_rerun_emit`, the rule the emit itself applies. The emit input is the `dispatch.emit` command and reply
in the fire journal that emitted this exact run id; with no such journal, it is read from the run's own emitted
script.

Also owns the owner inputs of a faithful re-emit: `question_source` (a sealed ask.md plus its sha256) and the
wording diff against it, which `dispatch.emit` reads too.

A `pipeline-<name>-*` re-run of a research run is answered from the records of the run it re-ran.

Negative-spec: computes only (no write, no emit, no fire); never replays the baked `rerun_emit` as the reply
(it only supplies input values when no journal does); apart from that origin run, never falls back to a
parent or sibling run's input, fire intake or sizing; refuses with a one-line reason when the run's own records do not carry enough.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Collection, Iterable, NamedTuple, Optional

from coordinator_core.ipc import CallerFacingValidationError, register_op

OP_KEY = "research.rerun_emit"

#: Newest-first cap on the fire journals searched for the run's emit input.
JOURNAL_SCAN_CAP = 2000

_SCHEMA = {
    "type": "object",
    "properties": {
        "run_id": {"type": "string", "minLength": 1, "description": "The halted or held research pipeline run."},
        "repo_root": {"type": "string", "description": "Repo holding the run; default the caller's worktree."},
        "revision_kinds": {
            "type": "object",
            "description": "Owner-declared {revision id: question|note|constraint|direction}; an undeclared revision keeps its own kind.",
        },
        "question_source": {
            "type": "object",
            "description": "{path, sha256}: the sealed ask.md whose question text the re-emit uses byte-for-byte.",
        },
    },
    "required": ["run_id"],
    "additionalProperties": False,
}

_CLOSE_SIZING = re.compile(r'(?<![\w$])"?sizing"?\s*:\s*("(?:[^"\\]|\\.)*")')
_EMIT_CALL = "dispatch.emit '"
_CLOSE_ACTION = "const NEXT_ACTION = "
#: A string literal (group 1, left alone) or a bare object key (group 2) of an emitted script's object literal.
_JS_BARE_KEY = re.compile(r'("(?:[^"\\]|\\.)*")|([A-Za-z_$][\w$]*)(?=\s*:)')


def _refuse(message: str) -> CallerFacingValidationError:
    return CallerFacingValidationError(f"research.rerun_emit: {message}")


_SHA256 = re.compile(r"[0-9a-fA-F]{64}")
_SECTION = re.compile(r"(?m)^## ([a-z0-9-]+)\n\n")


class QuestionSourceError(ValueError):
    """A `question_source` that cannot be used: bad shape, unreadable, sha mismatch or no question section."""


def _without_targets(body: str, indent: str) -> str:
    """``body`` with its leading `Target:` lines (and the blank line or indent after them) removed."""
    from coordinator_core.ops import _research_contract as rc

    while body.startswith(rc.TARGET_LINE_PREFIX):
        body = body.partition("\n")[2].removeprefix(indent)
    return body.strip()


def _item_end(body: str, at: int, number: int, known: list) -> int:
    """Where the combined item starting at ``at`` ends: after a `known` question text, else at the next `<number>. ` line."""
    from coordinator_core.ops import _research_contract as rc

    start = at
    while body.startswith(rc.TARGET_LINE_PREFIX, start) and (nl := body.find("\n", start)) >= 0:
        start = nl + 1 + (3 if body.startswith("   ", nl + 1) else 0)
    marker = f"\n{number}. "
    for text in known:
        end = start + len(text)
        if body.startswith(text, start) and (end == len(body) or body.startswith(marker, end)):
            return end
    found = body.find(marker, at)
    return found if found >= 0 else len(body)


def ask_questions(text: str, known: Iterable = ()) -> list[str]:
    """The question texts of an emitted ask.md, in order, byte-for-byte as written; [] when it has no question section.

    `known` texts settle where a combined question that itself holds a numbered list ends."""
    from coordinator_core.ops import _research_contract as rc
    from coordinator_core.ops.dispatch_emit import research_emit
    from coordinator_core.ops.dispatch_emit import research_requirement_map as rmap

    text = text.replace("\r\n", "\n")
    known = sorted({t for q in known if (t := str(q).strip())}, key=len, reverse=True)
    trailers = [
        research_emit.NOTES_HEADING, rmap.COVERAGE_HEADING, "## Not researched", "## Context files",
        research_emit._ROSTER_HEADING,
    ]
    ends = [m.start() for t in trailers for m in re.finditer(rf"(?m)^{re.escape(t)}$", text)]
    heads = list(_SECTION.finditer(text))

    def cut(head: re.Match, stops: list) -> str:
        end = min([s for s in stops if s >= head.end()], default=len(text))
        return text[head.end():end]

    stops = ends + [h.start() for h in heads]
    for head in heads:
        body = cut(head, stops)
        if head.group(1) == rc.COMBINED_SCOUT_ITEM and body.startswith("1. "):
            body = cut(head, ends).rstrip("\n")
            items, at, number = [], 3, 2
            while (nxt := _item_end(body, at, number, known)) < len(body):
                items.append(body[at:nxt])
                at, number = nxt + len(f"\n{number}. "), number + 1
            items.append(body[at:])
            return [_without_targets(item, "   ") for item in items]
    real = [h for h in heads if research_emit._slug(_without_targets(cut(h, stops), "\n")) == h.group(1)]
    stops = ends + [h.start() for h in real]
    return [_without_targets(cut(h, stops), "\n") for h in real]


def _unjoined(text: str, joined: Collection[str]) -> str:
    """``text`` without the requirement texts (of `joined`) an emit with no free question joined to its end."""
    rest, by_length = text, sorted(filter(None, joined), key=len, reverse=True)
    while True:
        tail = next((t for t in by_length if rest.endswith((f"\n\n{t}", f"; {t}"))), None)
        if tail is None:
            return text
        rest = rest[: -len(tail)]
        if rest.endswith("\n\n"):
            return rest[:-2]
        rest = rest[:-2]


def _asked(ask_text: str, own: Iterable, joined: Collection[str], known: Iterable = ()) -> list[str]:
    """The ask's question texts as the sizing would hold them: a full set's last one is `_unjoined`."""
    from coordinator_core.ops import _research_contract as rc

    texts = [str(q).strip() for q in own]
    asked = ask_questions(ask_text, [*texts, *known])
    if asked and len(texts) >= rc.MAX_SCOUT_QUESTIONS and asked[-1] not in texts:
        asked[-1] = _unjoined(asked[-1], joined)
    return asked


def read_question_source(
    root: Path, source: object, own: Iterable = (), joined: Collection[str] = (), known: Iterable = (),
) -> list[str]:
    """The question texts of the sealed ask `source` = `{path, sha256}` (path absolute or under ``root``).

    With the sizing's questions `own`, the texts line up with them: one the ask lists as not researched
    keeps its place. `joined` and `known` are as in `_asked`.
    Raises QuestionSourceError unless the file's bytes hash to the full 64-hex `sha256` and hold a question section.
    """
    if (
        not isinstance(source, dict) or set(source) != {"path", "sha256"}
        or not isinstance(source["path"], str) or not source["path"]
        or not isinstance(source["sha256"], str) or not _SHA256.fullmatch(source["sha256"])
    ):
        raise QuestionSourceError("question_source must be {path, sha256} with sha256 the full 64-hex digest")
    given = source["path"]
    try:
        data = (Path(root) / given).read_bytes()
        text = data.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise QuestionSourceError(f"question_source path {given} cannot be read ({type(exc).__name__})") from exc
    actual = hashlib.sha256(data).hexdigest()
    if actual != source["sha256"].lower():
        raise QuestionSourceError(
            f"question_source sha256 mismatch: {given} hashes to {actual}, given {source['sha256'].lower()}"
        )
    own = [str(q).strip() for q in own]
    questions = _asked(text, own, joined, known)
    if not questions:
        raise QuestionSourceError(f"question_source {given} holds no question section")
    for at, question in enumerate(own):
        if question not in questions and _is_skipped(question, text):
            questions.insert(at, question)
    return questions


def question_diff(sizing_questions: list, ask_texts: list) -> list[dict]:
    """`{question, sizing, ask}` for each sizing question whose text differs from the ask's at that place; `ask` is None past its end."""
    out = []
    for n, raw in enumerate(sizing_questions, 1):
        sizing_text = str(raw).strip()
        ask_text = ask_texts[n - 1] if n <= len(ask_texts) else None
        if sizing_text != ask_text:
            out.append({"question": n, "sizing": sizing_text, "ask": ask_text})
    return out


def format_diff(diff: list, label: str = "sizing") -> str:
    """One line naming every differing question; `label` names the side compared with the ask."""
    return "; ".join(f"question {d['question']}: {label} {d['sizing']!r} != ask {d['ask']!r}" for d in diff)


def _is_skipped(question: str, ask_text: str) -> bool:
    return f"- {question} (not researched: " in ask_text


def _unskipped(own: list, ask_text: str, asked: list) -> list[str]:
    """`own` without the questions `ask_text` lists under `## Not researched` instead of holding a section."""
    texts = [str(q).strip() for q in own]
    return [q for q in texts if q in asked or not _is_skipped(q, ask_text)]


def reworded_questions(
    own: list, ask_text: str, carried: Collection[str] = (), joined: Collection[str] = (), known: Iterable = (),
) -> list[dict]:
    """`question_diff` when the sizing questions `own` reword the recorded `ask_text`, else [].

    Reworded: a recorded question (not one of the `carried` revision texts) left `own` and `own` holds one
    the ask lacks. Only adding or only dropping questions is not a rewording.
    """
    asked = _asked(ask_text, own, joined, known)
    kept = _unskipped(own, ask_text, asked)
    gone = [a for a in asked[:len(kept)] if a not in kept and a not in carried]
    added = [q for q in kept if q not in asked]
    return question_diff(kept, asked) if gone and added else []


FORMAT_NOTES = "notes-section"
FORMAT_ROWS = "coverage-rows"
_NAME_SOURCE = "name the sealed ask with question_source {path, sha256}"


class RecordedRun(NamedTuple):
    """An earlier run a re-emit is checked against: its sealed ask (may be absent) and `research_ask` record."""

    run_id: str
    ask: Path
    record: dict


def _recorded_run(root: Path, run_id: str, ask: Optional[Path] = None) -> RecordedRun:
    from coordinator_core.ops.dispatch_emit import research_emit
    from coordinator_core.ops.dispatch_emit.emission_receipt import _read_receipt
    from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT

    receipt = _read_receipt(root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs") or {}
    if ask is None:
        brief = str(receipt.get("brief") or "")
        ask = root / (brief if Path(brief).name == research_emit.ASK_FILE else f"{RUN_DIR_ROOT}/{run_id}/{research_emit.ASK_FILE}")
    record = receipt.get("research_ask")
    return RecordedRun(run_id, ask, record if isinstance(record, dict) else {})


def recorded_runs(root: Path, sizing_rel: str, scratch_dir: Optional[str] = None) -> list[RecordedRun]:
    """The runs a re-emit of `sizing_rel` answers to, subject first: the one `scratch_dir` names (when that
    run was emitted from this sizing), then every
    halted or held run (newest first), then the newest unfinished one. [] for a first emit."""
    from coordinator_core.ops.dispatch_emit import pipeline_run, research_emit
    from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT

    out: list[RecordedRun] = []
    if scratch_dir:
        ask = root / scratch_dir / research_emit.ASK_FILE
        script = root / RUN_DIR_ROOT / f"{ask.parent.name}.workflow.mjs"
        if ask.is_file() and pipeline_run._sizing_binding(sizing_rel).search(_read_text(script)):
            out.append(_recorded_run(root, ask.parent.name, ask))
    ids = list(reversed(pipeline_run.carry_sources(root, sizing_rel)))
    newest = pipeline_run.newest_run_for_sizing(root, sizing_rel)
    if newest is not None and pipeline_run.pipeline_run_state(root, newest) != "finished":
        ids.append(newest)
    for run_id in ids:
        if all(run_id != r.run_id for r in out):
            out.append(_recorded_run(root, run_id))
    return out


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def recorded_format(subject: Optional[RecordedRun], sealed: Optional[Path] = None) -> str:
    """The ask format to rebuild: the subject's record, else the sealed ask (`sealed`, else the subject's) by
    whether it has a notes section; a first emit is `FORMAT_NOTES`."""
    from coordinator_core.ops.dispatch_emit import research_emit

    if subject is not None and subject.record.get("format") in (FORMAT_NOTES, FORMAT_ROWS):
        return subject.record["format"]
    path = sealed or (subject.ask if subject is not None else None)
    text = _read_text(path) if path is not None else ""
    if not text:
        return FORMAT_NOTES
    return FORMAT_NOTES if research_emit.NOTES_HEADING in text.split("\n") else FORMAT_ROWS


#: First-parent commits walked back from HEAD to find a sizing's earliest committed version.
HISTORY_WINDOW = 2000


def _committed_questions(root: Path, sizing_rel: str) -> list:
    """`research.questions` of the sizing's earliest committed version on HEAD's first-parent line; [] when
    there is none. Reads git objects in process, spawns nothing."""
    import yaml

    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.git_state import head_sha
    from coordinator_core.git.rollback_check import ABSENT, _blob_at_commit, _first_parent_ancestors

    try:
        head = head_sha(root)
        if not head:
            return []
        common = Path(resolve_git_common_dir(root))
        blob = None
        for _depth, sha in _first_parent_ancestors(common, head, HISTORY_WINDOW):
            found = _blob_at_commit(common, sha, sizing_rel)
            if found is None or found is ABSENT:
                break
            blob = found
        shown = read_object(common, blob) if blob else None
        if shown is None:
            return []
        research = (yaml.safe_load(shown[1].decode("utf-8")) or {}).get("research") or {}
        return list(research.get("questions") or ())
    except (OSError, ValueError, yaml.YAMLError, AttributeError, TypeError):
        return []


def _original_wording(root: Path, sizing_rel: str, subject: RecordedRun) -> tuple[list, str]:
    """`(questions, source)` of the first original wording on record for `subject`, else `([], "")`."""
    from coordinator_core.ops.dispatch_emit import pipeline_run
    from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT

    if subject.record.get("questions"):
        return list(subject.record["questions"]), f"the research_ask receipt of {subject.run_id}"
    base = root / RUN_DIR_ROOT

    def emitted_at(run_id: str) -> float:
        try:
            return (base / f"{run_id}.workflow.mjs").stat().st_mtime
        except OSError:
            return float("inf")

    needle = pipeline_run._sizing_binding(sizing_rel)
    born = emitted_at(subject.run_id)
    ids = (p.name[: -len(".workflow.mjs")] for p in base.glob("pipeline-research-*.workflow.mjs") if needle.search(_read_text(p)))
    for at, run_id in sorted((emitted_at(i), i) for i in ids):
        if run_id == subject.run_id or at >= born:
            continue
        other = _recorded_run(root, run_id)
        if other.ask != subject.ask and (asked := ask_questions(_read_text(other.ask))):
            return asked, f"the ask.md of {run_id}"
    committed = _committed_questions(root, sizing_rel)
    return (committed, "the earliest committed sizing") if committed else ([], "")


def check_wording(
    root: Path, sizing_rel: str, own: list, runs: list[RecordedRun], requirements: Callable[[], list[dict]],
) -> Optional[str]:
    """The `wording_check` of a re-emit without `question_source`, or None when there is no recorded ask.

    `requirements` reads the sizing's `recorded_requirements`, called only when a text differs. Raises QuestionSourceError when the sizing's questions `own`
    reword a recorded ask of `runs`, or the subject's ask differs from the original wording on record."""
    from coordinator_core.ops.dispatch_emit.research_requirement_map import ORIGIN_REVISE

    def reworded(texts: list, ask: Path, known: list) -> list[dict]:
        ask_text = _read_text(ask)
        if not reworded_questions(texts, ask_text, known=known):
            return []
        rows = requirements()
        carried = {r["text"] for r in rows if r["kind"] == "question" and r["origin"] == ORIGIN_REVISE}
        return reworded_questions(texts, ask_text, carried, {r["text"] for r in rows}, known)

    subject = next((r for r in runs if r.ask.is_file()), None)
    if not own or subject is None:
        return None
    for run in runs:
        if not run.ask.is_file():
            continue
        diff = reworded(own, run.ask, run.record.get("questions") or [])
        if diff:
            raise QuestionSourceError(
                f"the sizing's question text differs from the recorded ask {run.ask.as_posix()} "
                f"({format_diff(diff)}); {_NAME_SOURCE}"
            )
    original, source = _original_wording(root, sizing_rel, subject)
    if not original:
        return f"cannot be checked: no original wording on record for {subject.run_id}"
    diff = reworded(original, subject.ask, own)
    if diff:
        raise QuestionSourceError(
            f"unfaithful: the recorded ask {subject.ask.as_posix()} differs from the original wording in {source} "
            f"({format_diff(diff, 'original')}); {_NAME_SOURCE}"
        )
    return f"matches {source}"


def _fire_registry(root: Path) -> Path:
    """The fire registry directory of ``root``'s repo; tests replace this."""
    from coordinator_core.ops.workflow_fire.fire import _registry_dir

    return _registry_dir(str(root))


def _emit_input_in(journal: bytes, run_id: str) -> Optional[dict]:
    """The `dispatch.emit` params of the journal's agent whose reply names ``run_id``, else None."""
    prompts: dict = {}
    found: Optional[dict] = None
    for raw in journal.decode("utf-8", errors="replace").splitlines():
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "agent" and isinstance(event.get("prompt"), str):
            prompts[event.get("id")] = event["prompt"]
        elif kind == "agent-response" and isinstance(event.get("result"), dict):
            if event["result"].get("run_id") != run_id or event.get("id") not in prompts:
                continue
            prompt = prompts[event["id"]]
            start = prompt.find(_EMIT_CALL)
            if start < 0:
                continue
            try:
                value, _ = json.JSONDecoder().raw_decode(prompt, start + len(_EMIT_CALL))
            except ValueError:
                continue
            if isinstance(value, dict):
                found = value
    return found


def recorded_emit_input(root: Path, run_id: str) -> Optional[dict]:
    """The `dispatch.emit` params that emitted ``run_id``, read from the newest fire journal whose emit reply names that exact run id.

    Never raises; None when no journal records it.
    """
    try:
        headless = _fire_registry(root) / "headless"
        journals = sorted(
            ((p.stat().st_mtime, p) for p in headless.glob("*/journal.jsonl")), key=lambda item: item[0], reverse=True
        )
    except (OSError, RuntimeError):
        return None
    needle = run_id.encode("utf-8")
    for _mtime, path in journals[:JOURNAL_SCAN_CAP]:
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if needle not in data:
            continue
        found = _emit_input_in(data, run_id)
        if found is not None:
            return found
    return None


def _recorded_close(text: str, run_id: str) -> dict:
    """Read this run's resolved destination even when the fire journal has the original input."""
    try:
        start = text.index(_CLOSE_ACTION) + len(_CLOSE_ACTION)
        literal = _JS_BARE_KEY.sub(lambda m: m[1] or f'"{m[2]}"', text[start:].split("\n", 1)[0])
        action, _ = json.JSONDecoder().raw_decode(literal)
        close = action["params"]
        return close if close["run_id"] == run_id else {}
    except (ValueError, KeyError, TypeError):
        return {}


def _script_emit_input(close: dict, run_id: str) -> dict:
    """Use only the emit inputs preserved in this run's own research.close."""
    from coordinator_core.ops.dispatch_emit.op import _RESEARCH_REPLAY_PARAMS

    baked = close.get("rerun_emit")
    if not isinstance(baked, dict) or (close.get("local_root") and not close.get("scratch_dir")):
        raise _refuse(f"no fire journal records {run_id}'s emit input and its script records no re-runnable one")
    # A pipeline-route form carries resolved per-segment inputs, not the caller's research-route params.
    keys = ("fanout_group",) if "pipeline" in baked else _RESEARCH_REPLAY_PARAMS
    recorded = {key: baked[key] for key in keys if key in baked}
    if baked.get("local_only"):
        recorded["local_only"] = True
    if close.get("sizing"):
        recorded["from_sizing"] = close["sizing"]
    return recorded


def _normalized(root: Path, sizing_rel: str) -> str:
    from coordinator_core.ops.dispatch_emit.run_token import normalize_sizing_rel

    return str(normalize_sizing_rel(root, sizing_rel))


def _segments(script: Path, run_id: str, emit_input: dict, scratch: str) -> list:
    """`(manifest, inputs, None)` stand-ins carrying exactly what `_cadence_rerun_emit` reads, from the run's receipt and emit input."""
    from coordinator_core.ops.dispatch_emit.emission_receipt import _read_receipt

    receipt = _read_receipt(script)
    rows = receipt.get("segments") if receipt else None
    if not isinstance(rows, list) or not rows:
        raise _refuse(f"{run_id} has no emission receipt segments to recompute from")
    subjects = tuple(emit_input.get("subjects") or ())
    return [
        (
            SimpleNamespace(pipeline=str(row.get("pipeline") or "")),
            SimpleNamespace(
                brief=str(receipt.get("brief") or ""), scratch_dir=scratch, subjects=subjects,
                flags=dict(row.get("flags") or {}), lists={k: list(v) for k, v in (row.get("lists") or {}).items()},
                segment_key=row.get("segment") if len(rows) > 1 else None,
            ),
            None,
        )
        for row in rows
        if isinstance(row, dict)
    ]


def _owner_inputs(
    root: Path, run_id: str, sizing: Optional[str], emit_input: dict, params: dict, loaded: Optional[dict]
) -> tuple[dict, list, Optional[str]]:
    """`(owner params to replay, question_diff, wording_check)`; refuses a bad kind map or source, and, with no
    source, what `check_wording` refuses."""
    from coordinator_core.ops.dispatch_emit import research_emit
    from coordinator_core.ops.dispatch_emit import pipeline_run
    from coordinator_core.ops.dispatch_emit.op import _notes_of_run
    from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.research_requirement_map import recorded_requirements

    kinds, source = (
        params[k] if params.get(k) is not None else emit_input.get(k) for k in ("revision_kinds", "question_source")
    )
    owner = {k: v for k, v in (("revision_kinds", kinds), ("question_source", source)) if v is not None}
    if not sizing:
        if owner:
            raise _refuse(f"{', '.join(owner)} need a run emitted from a sizing")
        return owner, [], None
    rel = _normalized(root, sizing)

    def notes() -> list[dict]:
        return _notes_of_run(root, rel, pipeline_run.newest_run_for_sizing(root, rel), kinds)

    if kinds is not None:
        try:
            notes()
        except ValueError as exc:
            raise _refuse(str(exc)) from exc
    overridden = (emit_input.get("lists") or {}).get("questions")
    if loaded is None:
        return owner, [], None
    own = list((loaded.get("research") or {}).get("questions") or ())
    scratch = emit_input.get("scratch_dir") or f"{RUN_DIR_ROOT}/{run_id}"
    recorded = _recorded_run(root, run_id, root / scratch / research_emit.ASK_FILE)
    try:
        if source is not None:
            joined = {r["text"] for r in recorded_requirements(loaded, notes())}
            known = recorded.record.get("questions") or ()
            return owner, question_diff(own, read_question_source(root, source, own, joined, known)), None
        if overridden:
            return owner, [], None
        return owner, [], check_wording(root, rel, own, [recorded], lambda: recorded_requirements(loaded, notes()))
    except QuestionSourceError as exc:
        raise _refuse(str(exc)) from exc


def _rerun_folders(run_id: str, emit_input: dict, close: dict, loaded: Optional[dict]) -> tuple[dict, str]:
    """Prefer the emitted absolute scratch over a relative input or a new default after a registry change."""
    from coordinator_core.ops import _research_local
    from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT

    research = (loaded or {}).get("research") or {}
    if close.get("local_root"):
        emit_input = {**emit_input, "local_only": True}
    if close.get("scratch_dir") and _research_local.is_local_only(emit_input, research):
        emit_input = {**emit_input, "scratch_dir": close["scratch_dir"]}
    try:
        local = _research_local.run_folders(emit_input, research, run_id)
    except _research_local.LocalRootError as exc:
        raise _refuse(str(exc)) from exc
    if local is None:
        return emit_input, f"{RUN_DIR_ROOT}/{run_id}"
    _, scratch = local
    if not scratch.is_dir():
        raise _refuse(f"{run_id}'s original scratch_dir is missing: {scratch.as_posix()!r}")
    return {**emit_input, "local_only": True, "scratch_dir": scratch.as_posix()}, scratch.as_posix()


@register_op(OP_KEY, params_schema=_SCHEMA)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "research.rerun_emit": param `run_id` (a halted or held research run), `repo_root`,
    `revision_kinds`, `question_source` (all optional).

    Returns `{"ok": True, "op": "dispatch.emit", "params": {...}}`, the call that re-runs the run, recomputed under
    the running engine; with a `question_source`, also `question_diff` (the sealed ask against the sizing); without
    one, `wording_check` when the run has a recorded ask.
    Refuses (caller-facing, one line) a run that is neither halted nor held, a run whose
    emit input neither a fire journal nor its own script records, a sizing that the input and the run's `research.close` disagree on,
    an unknown revision id or kind, a `question_source` that fails its sha256, a sizing that rewords a question
    of the recorded ask when no source is named (or whose recorded ask differs from the original wording
    on record), and a shape with no re-run form. Writes nothing.
    """
    from coordinator_core.ops.dispatch_emit import pipeline_run, returned_halt, run_hold
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.emission_receipt import _read_receipt
    from coordinator_core.ops.dispatch_emit.op import _cadence_rerun_emit
    from coordinator_core.ops.dispatch_emit.sizing_fire import load_sizing

    run_id = params.get("run_id")
    if returned_halt.research_run_id(run_id) is None:
        raise _refuse("run_id must name a pipeline-research-* run or a re-run of one")
    given_root = params.get("repo_root") or repo_root
    if not given_root:
        raise _refuse("no repo root")
    root = Path(given_root)
    state = pipeline_run.pipeline_run_state(root, run_id)
    if state == "unknown":
        raise _refuse(f"{run_id} is not an emitted pipeline run under {root.as_posix()}")
    held = run_hold.read_hold_state(root / RECORD_DIR_ROOT / run_id).kind != run_hold.ABSENT
    if state != "halted" and not held:
        raise _refuse(f"{run_id} is neither halted nor held (state {state})")
    origin = returned_halt.origin_research_run(root, run_id)
    script = pipeline_run.emitted_pipeline_run(root, origin) if origin else None
    if script is None:
        raise _refuse(f"{run_id} is not a re-run of an emitted pipeline-research-* run")
    run_id = origin
    text = _read_text(script)
    close = _recorded_close(text, run_id)
    emit_input = recorded_emit_input(root, run_id)
    if emit_input is None:
        emit_input = _script_emit_input(close, run_id)
    try:
        close_sizing = [json.loads(m) for m in _CLOSE_SIZING.findall(text)]
    except ValueError:
        close_sizing = []
    close_sizing = next((s for s in close_sizing if isinstance(s, str) and s), None)
    given = emit_input.get("from_sizing")
    if isinstance(given, str) and given and close_sizing and _normalized(root, given) != _normalized(root, close_sizing):
        raise _refuse(f"the emit input's sizing {given} and the run's research.close sizing {close_sizing} disagree")
    sizing = given if isinstance(given, str) and given else close_sizing
    loaded = None
    if sizing:
        try:
            loaded = load_sizing(root, _normalized(root, sizing))
        except (OSError, ValueError) as exc:
            if params.get("question_source") is not None or emit_input.get("question_source") is not None:
                raise _refuse(f"sizing {sizing} cannot be read ({type(exc).__name__})") from exc
    emit_input, scratch = _rerun_folders(run_id, emit_input, close, loaded)
    owner, diff, wording = _owner_inputs(root, run_id, sizing, emit_input, params, loaded)
    replay = {**emit_input, **({"from_sizing": sizing} if sizing else {}), **owner}
    # The receipt's resolved lookup outranks the input: a repo setting is absent from it and HEAD may have moved.
    lookup = (_read_receipt(script) or {}).get("code_lookup")
    if isinstance(lookup, dict) and lookup.get("applied"):
        replay["code_lookup"] = {"mode": lookup.get("mode"), "commit": lookup.get("commit")}
    segments = _segments(script, run_id, emit_input, scratch)
    if (len(segments) > 1 or replay.get("local_only")) and not (replay.get("from_sizing") or replay.get("ask")):
        raise _refuse(f"{run_id} records neither a sizing nor an ask to re-run from")
    rerun = _cadence_rerun_emit(root, segments, replay)
    if not rerun:
        raise _refuse(f"{run_id} has no re-run form (subject-bearing emit or missing segments)")
    return {
        "ok": True, "op": "dispatch.emit", "params": rerun,
        **({"question_diff": diff} if "question_source" in owner else {}),
        **({"wording_check": wording} if wording else {}),
    }
