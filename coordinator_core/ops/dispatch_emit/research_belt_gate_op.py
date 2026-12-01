"""`dispatch.research_belt_gate`: did each plugin-declared research-belt provider deliver valid output.

In process, no spawn. A pre-planning provider owes `<run>/pre-planning/<plugin>/research-found-material.json`
and, where it writes one, a valid `corpus-basis.md` (a provider whose declared
`output_contract` is `json-only` is never read for it); an end-of-run provider owes `<run>/end-of-run/<plugin>.md`.
On ok the pre-planning gate merges the providers' files into `<run>/corpus-basis.md` and
`<run>/research-found-material.json`. Insufficiency is derived from fields, never from the verdict alone.
"""
from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath
from typing import Any, Optional

import yaml

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import ask_contract as ac
from coordinator_core.ops.dispatch_emit import research_belts as _belts
from coordinator_core.ops.dispatch_emit import ue_mandatory_belt as _mandatory
from coordinator_core.ops.dispatch_emit.research_belts import SLOT_END_OF_RUN, SLOT_PRE_PLANNING

OP_NAME = "dispatch.research_belt_gate"
VERDICT_OK = "ok"
VERDICT_RESEARCH_LEG = "research_leg"
ANSWERS_DIR = "pre-planning/research-leg"
ANSWER_SCHEMA = "research-answer"
MERGE_PRODUCER = "coordinator:research-belt-merge"
BASIS_FILE = "corpus-basis.md"
FOUND_FILE = "research-found-material.json"

_CONFIDENCES = ("high", "med", "low")
_VERDICTS = ("SUFFICIENT", "INSUFFICIENT")
_PRODUCER = re.compile(r"^[a-z0-9-]+:[a-z0-9-]+$")
_FRONT = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.S)
_HEADING = re.compile(r"^##[ \t]+(\S.*?)[ \t]*$", re.M)
_FENCE = re.compile(r"```ya?ml\r?\n(.*?)```", re.S)
_RUBRIC = re.compile(
    r"^\s*(?:#{1,6}\s+(?:\d+[.)]\s*)?(?:[^:\n]*:\s*)?|(?:[-*]|\d+[.)])\s*(?:[^:\n]*:\s*)?)?(PASS|FINDING|MISS)\b")
_FINDING_KEYS = ("topic", "tool", "query", "cite", "summary")
_THIN_KEYS = ("topic", "owner", "note")


class _Bad(Exception):
    """A provider output violates its contract; the text names every violation."""


def _blank(value: Any) -> bool:
    return value is None or str(value).strip() == "" or (isinstance(value, (list, dict)) and not value)


def _rel(value: Any, root: Path) -> str:
    """`value` as a repo-relative forward-slash path when it sits under `root`, else forward-slashed as given."""
    text = str(value or "").strip().replace("\\", "/")
    if not text:
        return ""
    if Path(text).is_absolute():
        try:
            return Path(text).resolve().relative_to(root.resolve()).as_posix()
        except (OSError, ValueError):
            return text
    return PurePosixPath(text).as_posix()


def _check_rows(doc: dict, key: str, fields: tuple[str, ...], problems: list[str]) -> list[dict]:
    rows = doc.get(key)
    if not isinstance(rows, list):
        problems.append(f"{key} must be a list")
        return []
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or set(row) != set(fields) or any(
            not isinstance(row[k], str) or not row[k].strip() for k in fields
        ):
            problems.append(f"{key}[{i}] must be an object with exactly non-empty string {list(fields)}")
    return rows


def _check_found(raw: bytes, agent_type: str, sizing: str, root: Path) -> dict:
    """The parsed research-found-material.json when it conforms; `_Bad` otherwise."""
    if not raw.strip():
        raise _Bad(f"{FOUND_FILE} is empty")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise _Bad(f"{FOUND_FILE} is not JSON: {exc}")
    if not isinstance(doc, dict):
        raise _Bad(f"{FOUND_FILE} is not an object")
    problems: list[str] = []
    allowed = {"schema", "schema_version", "producer", "sizing", "findings", "thin_corpus"}
    problems += [f"missing key {k!r}" for k in sorted(allowed - set(doc))]
    problems += [f"unknown key {k!r}" for k in sorted(set(doc) - allowed)]
    if doc.get("schema") != "research-found-material":
        problems.append("schema must be 'research-found-material'")
    version = doc.get("schema_version")
    if isinstance(version, bool) or version != 1:
        problems.append("schema_version must be 1")
    producer = doc.get("producer")
    if not (isinstance(producer, str) and _PRODUCER.match(producer)):
        problems.append("producer must match <plugin>:<agent>")
    elif producer != agent_type:
        problems.append(f"producer {producer!r} is not the provider's agent {agent_type!r}")
    doc_sizing = doc.get("sizing")
    if not (isinstance(doc_sizing, str) and doc_sizing.strip()):
        problems.append("sizing must be a non-empty string")
    elif _rel(doc_sizing, root) != sizing:
        problems.append(f"sizing {doc_sizing!r} is not this run's sizing {sizing!r}")
    findings = _check_rows(doc, "findings", _FINDING_KEYS, problems)
    thin = _check_rows(doc, "thin_corpus", _THIN_KEYS, problems)
    if not problems and not findings and not thin:
        problems.append("findings and thin_corpus are both empty")
    if problems:
        raise _Bad(f"{FOUND_FILE}: " + "; ".join(problems))
    return doc


def _sections(body: str) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """`{id: (heading rest, section text)}` for each `## <id>` heading, and the repeated ids."""
    heads = list(_HEADING.finditer(body))
    out: dict[str, tuple[str, str]] = {}
    repeated: list[str] = []
    for i, m in enumerate(heads):
        did, _, rest = m.group(1).partition(" ")
        did = did.rstrip(":.")
        end = heads[i + 1].start() if i + 1 < len(heads) else len(body)
        if did in out:
            repeated.append(did)
        out[did] = (rest.strip(), body[m.end():end])
    return out, repeated


def _check_section(did: str, confidence: str, text: str, problems: list[str]) -> None:
    m = _FENCE.search(text)
    if not m:
        problems.append(f"{did}: section has no fenced yaml block")
        return
    try:
        block = yaml.safe_load(m.group(1))
    except yaml.YAMLError as exc:
        problems.append(f"{did}: section yaml does not parse: {exc}")
        return
    if not isinstance(block, dict):
        problems.append(f"{did}: section yaml is not a mapping")
        return
    if block.get("confidence") not in _CONFIDENCES:
        problems.append(f"{did}: block confidence must be one of {list(_CONFIDENCES)}")
    elif block["confidence"] != confidence:
        problems.append(f"{did}: block confidence {block['confidence']!r} differs from front-matter {confidence!r}")
    sources = block.get("sources")
    cited = isinstance(sources, list) and any(
        isinstance(s, dict) and not _blank(s.get("corpus_path")) for s in sources
    )
    method = block.get("recommended_method")
    if not (isinstance(method, str) and method.strip() and cited):
        if confidence != "low":
            problems.append(f"{did}: a {confidence} decision needs a non-empty recommended_method and a source with a corpus_path")
    if confidence == "low" and _blank(block.get("gaps")):
        problems.append(f"{did}: a low decision needs gaps saying what is thin")


def _check_basis(raw: bytes) -> dict:
    """`{front, sections, low, commissions}` of a conforming corpus-basis.md; `_Bad` otherwise."""
    if not raw.strip():
        raise _Bad(f"{BASIS_FILE} is empty")
    m = _FRONT.match(raw.decode("utf-8", errors="replace"))
    if not m:
        raise _Bad(f"{BASIS_FILE} does not open with a YAML front-matter block")
    try:
        front = yaml.safe_load(m.group(1))
    except yaml.YAMLError as exc:
        raise _Bad(f"{BASIS_FILE} front-matter does not parse: {exc}")
    if not isinstance(front, dict):
        raise _Bad(f"{BASIS_FILE} front-matter is not a mapping")
    problems: list[str] = []
    verdict = front.get("verdict")
    if verdict not in _VERDICTS:
        problems.append(f"verdict must be one of {list(_VERDICTS)}")
    if front.get("overall_confidence") not in _CONFIDENCES:
        problems.append(f"overall_confidence must be one of {list(_CONFIDENCES)}")
    decisions = front.get("decisions")
    if not isinstance(decisions, list) or not decisions:
        problems.append("decisions must be a non-empty list")
        decisions = []
    ids: list[str] = []
    conf: dict[str, str] = {}
    for i, d in enumerate(decisions):
        if not (isinstance(d, dict) and not _blank(d.get("id")) and not _blank(d.get("decision"))
                and d.get("confidence") in _CONFIDENCES):
            problems.append(f"decisions[{i}] needs id, decision and confidence in {list(_CONFIDENCES)}")
            continue
        did = str(d["id"])
        if did in conf:
            problems.append(f"decision id {did} repeated")
        ids.append(did)
        conf[did] = d["confidence"]
    commissions = front.get("research_commissions")
    if not isinstance(commissions, list):
        problems.append("research_commissions must be a list")
        commissions = []
    seen: set[str] = set()
    for i, c in enumerate(commissions):
        if not (isinstance(c, dict) and not _blank(c.get("id")) and not _blank(c.get("question"))):
            problems.append(f"research_commissions[{i}] needs id and question")
            continue
        if str(c["id"]) in seen:
            problems.append(f"commission id {c['id']} repeated")
        seen.add(str(c["id"]))
        if c.get("decision_id") is not None and str(c["decision_id"]) not in conf:
            problems.append(f"research_commissions[{i}].decision_id {c['decision_id']!r} names no decision")
    sections, repeated = _sections(m.group(2))
    problems += [f"{did}: heading appears more than once" for did in repeated]
    for did in ids:
        if did not in sections:
            problems.append(f"{did}: no `## {did}` section")
        else:
            _check_section(did, conf[did], sections[did][1], problems)
    low = [did for did in ids if conf[did] == "low"]
    derived = "INSUFFICIENT" if (low or commissions) else "SUFFICIENT"
    if verdict in _VERDICTS and verdict != derived:
        problems.append(f"verdict {verdict} contradicts the fields: derived {derived}")
    if verdict == "INSUFFICIENT" and not commissions:
        problems.append("verdict INSUFFICIENT carries no research_commissions row")
    if problems:
        raise _Bad(f"{BASIS_FILE}: " + "; ".join(problems))
    return {"front": front, "sections": {d: sections[d] for d in ids}, "low": low, "commissions": commissions}


def _qualify(plugin: str, did: str) -> str:
    """`did` as `<plugin>/<id>`, so two providers never share an id."""
    return did if did.startswith(f"{plugin}/") else f"{plugin}/{did}"


def _merge_basis(parts: list[tuple[str, dict]]) -> bytes:
    """One corpus-basis.md from conforming ones; every decision and commission id becomes `<plugin>/<id>`."""
    decisions: list[dict] = []
    commissions: list[dict] = []
    body: list[str] = []
    ranks = [_CONFIDENCES.index(b["front"]["overall_confidence"]) for _, b in parts]
    for plugin, basis in parts:
        for d in basis["front"]["decisions"]:
            decisions.append({**d, "id": _qualify(plugin, str(d["id"]))})
        for c in basis["commissions"]:
            row = {**c, "id": _qualify(plugin, str(c["id"]))}
            if c.get("decision_id") is not None:
                row["decision_id"] = _qualify(plugin, str(c["decision_id"]))
            commissions.append(row)
        for did, (rest, text) in basis["sections"].items():
            head = f"## {_qualify(plugin, did)}" + (f" {rest}" if rest else "")
            body.append(head + text.rstrip("\n") + "\n")
    front = {
        "verdict": "INSUFFICIENT" if commissions or any(d["confidence"] == "low" for d in decisions) else "SUFFICIENT",
        "decisions": decisions,
        "overall_confidence": _CONFIDENCES[max(ranks)],
        "research_commissions": commissions,
    }
    head = yaml.safe_dump(front, sort_keys=False, allow_unicode=True)
    return ("---\n" + head + "---\n\n" + "\n".join(body)).encode("utf-8")


def _halt(cause: str, plugin: str, message: str, **extra: Any) -> dict:
    return _reply(ac.HALT_RESEARCH_BELT, cause=cause, plugin=plugin, message=message, **extra)


def _reply(verdict: str, **fields: Any) -> dict:
    out: dict[str, Any] = {
        "verdict": verdict, "cause": None, "plugin": None, "decision_ids": [], "low_confidence_ids": [],
        "gap_ids": [], "commissions": [], "thin": [], "findings": [],
    }
    out.update(fields)
    return out


def _read(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes() if path.is_file() else None
    except OSError:
        return None


def _pre_planning(
    run_dir: Path, providers: list[dict], sizing: str, research: bool, root: Path, answers: bool = False,
) -> dict:
    found: list[tuple[str, dict, bytes]] = []
    basis: list[tuple[str, dict, bytes]] = []
    for p in providers:
        plugin = p["plugin"]
        base = run_dir / SLOT_PRE_PLANNING / plugin
        raw = _read(base / FOUND_FILE)
        if raw is None:
            return _halt(ac.BELT_CAUSE_OUTPUT_MISSING, plugin, f"{plugin}: {FOUND_FILE} was not written under {base.relative_to(root).as_posix()}")
        try:
            found.append((plugin, _check_found(raw, str(p.get("agent_type") or ""), sizing, root), raw))
            raw_basis = _read(base / BASIS_FILE) if _belts.owes_basis(p) else None
            if raw_basis is not None:
                basis.append((plugin, _check_basis(raw_basis), raw_basis))
        except _Bad as exc:
            return _halt(ac.BELT_CAUSE_OUTPUT_MALFORMED, plugin, f"{plugin}: {exc}")
    owing = [p for p in providers if _belts.owes_basis(p)]
    if not basis and not research and owing:
        names = ", ".join(p["plugin"] for p in owing)
        return _halt(ac.BELT_CAUSE_OUTPUT_MISSING, names, f"no provider ({names}) wrote {BASIS_FILE}; a building run owes at least one")
    thin = [{**row, "plugin": plugin} for plugin, doc, _ in found for row in doc["thin_corpus"]]
    findings = [{**row, "plugin": plugin} for plugin, doc, _ in found for row in doc["findings"]]
    decision_ids = [_qualify(pl, d) for pl, b, _ in basis for d in b["sections"]]
    low = [_qualify(pl, d) for pl, b, _ in basis for d in b["low"]]
    commissions = [
        {**c, "id": _qualify(pl, str(c["id"])), "plugin": pl,
         **({"decision_id": _qualify(pl, str(c["decision_id"]))} if c.get("decision_id") is not None else {})}
        for pl, b, _ in basis for c in b["commissions"]
    ]
    shared = dict(
        decision_ids=decision_ids, low_confidence_ids=low, gap_ids=[c["id"] for c in commissions],
        commissions=commissions, thin=thin, findings=findings,
    )
    if research or not (low or commissions):
        return _reply(VERDICT_OK, written=_publish(run_dir, found, basis, sizing, root), **shared)
    rows = _leg_rows(basis, commissions)
    shared["commissions"] = rows
    shared["gap_ids"] = [r["id"] for r in rows]
    if not answers:
        _clear_answers(run_dir, rows)
        return _reply(VERDICT_RESEARCH_LEG, **shared)
    answered, missing = _read_answers(run_dir, rows)
    if missing:
        ids = [r["id"] for r in missing]
        text = f"the research leg left commissions unanswered: {ids}"
        return _halt(
            ac.BELT_CAUSE_KNOWLEDGE_GAP, ", ".join(sorted({r["plugin"] for r in missing})), text,
            **{**shared, "commissions": missing, "reason": text})
    written = _publish(run_dir, found, basis, sizing, root, answered)
    answers_dir = (run_dir / ANSWERS_DIR).relative_to(root).as_posix()
    return _reply(VERDICT_OK, written=written, answered_ids=[r["id"] for r, _ in answered], answers_dir=answers_dir, **shared)


def _gaps_text(section: str) -> str:
    """The `gaps` string of a section's fenced yaml block, or empty."""
    m = _FENCE.search(section)
    try:
        block = yaml.safe_load(m.group(1)) if m else None
    except yaml.YAMLError:
        return ""
    gaps = block.get("gaps") if isinstance(block, dict) else None
    return "" if _blank(gaps) else str(gaps).strip()


def _leg_rows(basis: list, commissions: list[dict]) -> list[dict]:
    """The basis commissions, plus one grounding commission per low decision no commission names."""
    covered = {c.get("decision_id") for c in commissions}
    rows = list(commissions)
    for plugin, parsed, _ in basis:
        for did in parsed["low"]:
            qualified = _qualify(plugin, did)
            if qualified in covered:
                continue
            gaps = _gaps_text(parsed["sections"][did][1])
            rows.append({
                "id": f"{plugin}/ground-{did.removeprefix(plugin + '/')}",
                "plugin": plugin, "decision_id": qualified,
                "question": f"Ground decision {qualified}: {gaps}",
            })
    return rows


def _answer_path(run_dir: Path, commission_id: str) -> Optional[Path]:
    safe = commission_id.replace("/", "__")
    return run_dir / ANSWERS_DIR / f"{safe}.json" if safe_id(safe) else None


def _clear_answers(run_dir: Path, rows: list[dict]) -> None:
    """Remove each commission's answer file so only an answer written after this `research_leg` reply can satisfy the regate."""
    for row in rows:
        path = _answer_path(run_dir, row["id"])
        if path is not None:
            path.unlink(missing_ok=True)


def _read_answers(run_dir: Path, rows: list[dict]) -> tuple[list[tuple[dict, dict]], list[dict]]:
    """`(row, answer doc)` for each commission with a valid answer file, and the rows without one."""
    answered: list[tuple[dict, dict]] = []
    missing: list[dict] = []
    for row in rows:
        path = _answer_path(run_dir, row["id"])
        raw = _read(path) if path is not None else None
        try:
            doc = json.loads(raw.decode("utf-8")) if raw else None
        except (ValueError, UnicodeDecodeError):
            doc = None
        cites = doc.get("cites") if isinstance(doc, dict) else None
        valid = (
            isinstance(doc, dict) and doc.get("schema") == ANSWER_SCHEMA and doc.get("commission_id") == row["id"]
            and isinstance(doc.get("answer"), str) and doc["answer"].strip()
            and isinstance(cites, list) and bool(cites)
            and all(isinstance(c, str) and c.strip() for c in cites)
        )
        if valid:
            answered.append((row, doc))
        else:
            missing.append(row)
    return answered, missing


def _answers_section(answered: list[tuple[dict, dict]]) -> str:
    """The `## Research answers` section: one `###` entry per commission id with its answer and cites."""
    parts = ["## Research answers\n"]
    for row, doc in answered:
        cites = "\n".join(f"- {c.strip()}" for c in doc["cites"])
        parts.append(f"### {row['id']}\n\n{doc['answer'].strip()}\n\nCites:\n{cites}\n")
    return "\n".join(parts)


def _publish(
    run_dir: Path, found: list, basis: list, sizing: str, root: Path, answered: Optional[list] = None,
) -> list[str]:
    """Write the run-level files through the atomic primitive: byte copies for one file, a merge for several; `answered` appends the research-answers section to the basis."""
    run_dir.mkdir(parents=True, exist_ok=True)
    if len(found) == 1:
        found_bytes = found[0][2]
    else:
        merged = {
            "schema": "research-found-material", "schema_version": 1, "producer": MERGE_PRODUCER, "sizing": sizing,
            "findings": [row for _, doc, _ in found for row in doc["findings"]],
            "thin_corpus": [row for _, doc, _ in found for row in doc["thin_corpus"]],
        }
        found_bytes = (json.dumps(merged, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    written = []
    atomic_write_bytes(run_dir / FOUND_FILE, found_bytes)
    written.append((run_dir / FOUND_FILE).relative_to(root).as_posix())
    if basis:
        basis_bytes = _merge_basis([(pl, b) for pl, b, _ in basis])
        if answered:
            basis_bytes += ("\n" + _answers_section(answered)).encode("utf-8")
        atomic_write_bytes(run_dir / BASIS_FILE, basis_bytes)
        written.append((run_dir / BASIS_FILE).relative_to(root).as_posix())
    return written


def _end_of_run(run_dir: Path, providers: list[dict], root: Path, *, binding: bool = False) -> dict:
    findings: list[dict] = []
    for p in providers:
        plugin = p["plugin"]
        path = run_dir / SLOT_END_OF_RUN / f"{plugin}.md"
        raw = _read(path)
        text = (raw or b"").decode("utf-8", errors="replace")
        rubric = [(m.group(1), line.strip()) for line in text.splitlines() if (m := _RUBRIC.search(line))]
        if not rubric:
            first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
            why = ("is missing" if raw is None else "is empty" if not text.strip()
                   else f"holds no PASS, FINDING or MISS line; first line: {first[:160]!r}")
            return _halt(ac.BELT_CAUSE_OUTPUT_MALFORMED, plugin, f"{plugin}: report {path.relative_to(root).as_posix()} {why}")
        findings += [{"plugin": plugin, "kind": kind, "text": line} for kind, line in rubric if kind != "PASS"]
    if binding and findings:
        first = findings[0]
        return _halt(
            ac.BELT_CAUSE_ALIGNMENT_FINDING, first["plugin"],
            f"the end-of-run aligner reported {len(findings)} FINDING or MISS line(s); first: {first['text'][:200]}",
            findings=findings)
    return _reply(VERDICT_OK, findings=findings)


def _sizing_tshirt(sizing: str, root: Path) -> Optional[str]:
    """`estimate.tshirt` of the sizing at `sizing` under `root`, or None when unreadable."""
    if not sizing:
        return None
    try:
        doc = yaml.safe_load((root / sizing).read_text(encoding="utf-8"))
        value = (doc.get("estimate") or {}).get("tshirt")
    except (OSError, ValueError, AttributeError, yaml.YAMLError):
        return None
    return value if isinstance(value, str) and value.strip() else None


def _mandatory_miss(slot: str, rows: list[dict], tshirt: Any, sizing: str, root: Path) -> Optional[dict]:
    """The `declaration_missing` halt when `slot` is mandatory for this run and no provider reached the gate."""
    size = tshirt if isinstance(tshirt, str) and tshirt.strip() else _sizing_tshirt(sizing, root)
    miss = _mandatory.missing_mandatory(_mandatory.mandatory_slots(root, size), {slot: rows})
    if not any(s == slot for s, _ in miss):
        return None
    declared = _belts.resolve(slot, root, writes=())["providers"]
    if declared:
        why = f"{', '.join(p['plugin'] for p in declared)} declares the {slot} agent but it was size-gated out at {size or 'unknown size'}"
    else:
        why = f"no installed plugin declares a {slot} agent"
    return _halt(_mandatory.CAUSE_DECLARATION_MISSING, None, f"a UE repo run owes a {slot} research belt: {why}")


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Verdict for the research-belt `slot` of run `run_id`.

    Params: ``run_id``, ``slot`` (`pre-planning` or `end-of-run`), ``providers`` (the resolver's provider
    rows), ``sizing`` (the run's sizing path; owed by pre-planning), optional ``research`` (true: the run
    has no building step, so `corpus-basis.md` is not owed, and a knowledge gap is carried forward as ``commissions`` on an ok
    reply whatever their sources), optional ``answers`` (true: read each commission's answer under
    `pre-planning/research-leg/`; all valid publishes with a `## Research answers` section, else halts `knowledge_gap`
    naming the unanswered ids), optional ``tshirt`` (the run's size at fire
    time; absent, `estimate.tshirt` of ``sizing`` is read, and an unknown size in a UE repo counts as M or above).
    In a UE repo a run at M or above owes both slots: no provider halts `declaration_missing`, and an end-of-run FINDING or MISS halts `alignment_finding`. The root is the `repo_root` argument, never a param. Returns ``{verdict:
    ok|research_leg|research_belt|refused, cause, plugin, decision_ids, low_confidence_ids, gap_ids, commissions, thin,
    findings, message?, written?, answered_ids?, answers_dir?}``; a building run's gap replies ``research_leg`` with the
    commissions to answer, a grounding commission synthesized for each low decision none names; a ``refused`` reply also carries ``ok: false`` and ``error``: ``cause`` is one of `ask_contract.BELT_CAUSES` on a halt; ``thin``
    rows are routed flags and never halt; end-of-run ``findings`` are reported and never halt, except in a UE repo at M or above, where a FINDING or MISS line halts `alignment_finding`. Writes
    only the pre-planning run-level files, and only on ok.
    """
    params = params if isinstance(params, dict) else {}
    # invariant: the engine hands a common_dir-scoped op the git common dir (`<repo>/.git`); run dirs live under the worktree.
    root = Path(repo_root) if repo_root else Path.cwd()
    try:
        root = main_worktree_root(root)
    except ValueError:
        pass
    run_id, slot, providers = params.get("run_id"), params.get("slot"), params.get("providers")
    if not (isinstance(run_id, str) and safe_id(run_id)):
        return _refused("run_id must be one safe path segment")
    if slot not in (SLOT_PRE_PLANNING, SLOT_END_OF_RUN):
        return _refused(f"slot must be {SLOT_PRE_PLANNING!r} or {SLOT_END_OF_RUN!r}")
    if not isinstance(providers, list) or not all(isinstance(p, dict) for p in providers):
        return _refused("providers must be a list of provider rows")
    for p in providers:
        if not (isinstance(p.get("plugin"), str) and safe_id(p["plugin"])):
            return _refused(f"plugin {p.get('plugin')!r} is not one safe path segment")
    rows = sorted(providers, key=lambda p: p["plugin"])
    sizing = _rel(params.get("sizing"), root)
    if slot == SLOT_PRE_PLANNING and rows and not sizing:
        return _refused("sizing is required for pre-planning")
    absent = [p["plugin"] for p in rows if p.get("missing")]
    if absent:
        names = ", ".join(absent)
        return _halt(ac.BELT_CAUSE_AGENT_MISSING, names, f"the selected agent is not installed for: {names}")
    size = params.get("tshirt") if isinstance(params.get("tshirt"), str) and params["tshirt"].strip() else _sizing_tshirt(sizing, root)
    if not rows:
        miss = _mandatory_miss(slot, rows, size, sizing, root)
        if miss is not None:
            return miss
    binding = bool(_mandatory.mandatory_slots(root, size))
    run_dir = root / "state" / "warp" / run_id
    if slot == SLOT_PRE_PLANNING:
        if not rows:
            return _reply(VERDICT_OK)
        return _pre_planning(run_dir, rows, sizing, bool(params.get("research")), root, bool(params.get("answers")))
    return _end_of_run(run_dir, rows, root, binding=binding) if rows else _reply(VERDICT_OK)


def _refused(message: str) -> dict:
    return _reply("refused", ok=False, error=message, message=message)
