"""`dispatch.research_belt_gate`: did each plugin-declared research-belt provider deliver valid output.

In process, no spawn. A pre-planning provider owes `<run>/pre-planning/<plugin>/research-found-material.json`
and, where it writes one, a valid `corpus-basis.md` (a provider whose declared
`output_contract` is `json-only` is never read for it; an empty `decisions` list is valid there); an end-of-run provider owes `<run>/end-of-run/<plugin>.md`.
On ok the pre-planning gate merges the providers' files into `<run>/corpus-basis.md` and
`<run>/research-found-material.json`. Insufficiency is derived from fields, never from the verdict alone.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import re
import stat
import tomllib
from os import scandir
from pathlib import Path, PurePosixPath
from typing import Any, Callable, NamedTuple, Optional, Sequence

import yaml

from coordinator_core._settings_home import settings_home
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.git.git_state import head_sha
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import ask_contract as ac
from coordinator_core.ops.dispatch_emit import research_belts as _belts
from coordinator_core.ops.dispatch_emit import ue_mandatory_belt as _mandatory
from coordinator_core.ops.dispatch_emit import ue_research_route as _ue
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_ID_PREFIX
from coordinator_core.ops.dispatch_emit.pipeline_run import mark_halted
from coordinator_core.ops.dispatch_emit.research_belts import SLOT_END_OF_RUN, SLOT_PRE_PLANNING
from coordinator_core.ops.sizing_intake_contract import read_em_context_paths
from coordinator_core.rulings.citations import expand_full_text
from coordinator_core.session import record_homes

OP_NAME = "dispatch.research_belt_gate"
VERDICT_OK = "ok"
VERDICT_RESEARCH_LEG = "research_leg"
VERDICT_CARRIED = "carried"
VERDICT_GAP = "gap"
GAP_NO_PRIOR_FOUND = "no_prior_found_material"
ANSWERS_DIR = "pre-planning/research-leg"
ANSWER_SCHEMA = "research-answer"
MERGE_PRODUCER = "coordinator:research-belt-merge"
BASIS_FILE = "corpus-basis.md"
FOUND_FILE = "research-found-material.json"
VIA_NOTE_DEGRADED = "revise_note_degraded"

_CONFIDENCES = ("high", "med", "low")
_VERDICTS = ("SUFFICIENT", "INSUFFICIENT")
_PRODUCER = re.compile(r"^[a-z0-9-]+:[a-z0-9-]+$")
_FRONT = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.S)
_HEADING = re.compile(r"^##[ \t]+(\S.*?)[ \t]*$", re.M)
_FENCE = re.compile(r"```ya?ml\r?\n(.*?)```", re.S)
_RUBRIC = re.compile(
    r"^\s*(?:#{1,6}\s+(?:\d+[.)]\s*)?(?:[^\n]*:\s*)?|(?:[-*]|\d+[.)])\s*(?:[^:\n]*:\s*)?)?(PASS|FINDING|MISS)\b")
_NON_HALTING_LABEL = re.compile(r"\b(?:minor|disclosed|not a finding)\b", re.I)
_UNSOURCED_UE_CLAIM = re.compile(r"\b(?:unsourced|undisclosed)\b", re.I)
_BELT_SELF = re.compile(
    r"\bbelt[-_ ]self\b|\b(?:no|missing|lacks?|without|unpinned)\b[^\n]{0,40}\bsha\b[^\n]{0,20}\bpins?\b"
    r"|\bnon[- ]bearing\b|\b(?:do(?:es)?n[o']?t|not)\s+bear\b"
    r"|\bengine_domain_status\b|reference-library[\W_]{1,4}status\b|\bprobe\b[^\n]{0,40}\bnot (?:run|exposed)\b", re.I)
_FINDING_KEYS = ("topic", "tool", "query", "cite", "summary")
_THIN_KEYS = ("topic", "owner", "note")
_SHA = re.compile(r"[0-9a-f]{40}")
_PIN = re.compile(r"(?:@|\bsha[:=]\s*)[0-9a-f]{7,40}\b")
_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://\S+$")
_LINE_SUFFIX = re.compile(r"(?::\d+){1,2}$")
_BAND_STORE = re.compile(r"^(.+)-[0-9a-f]{16}\.literal\.sqlite$")
_SOURCE_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s`'\"<>)\]]+|[\w.~-]+(?:/[\w.~@-]+)+")
_REVISE_NOTES = re.compile(r"^##[ \t]+Revise notes\b.*?$(.*?)(?=^##[ \t]|\Z)", re.M | re.S)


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


def _check_rows(
    doc: dict, key: str, fields: tuple[str, ...], problems: list[str], optional: tuple[str, ...] = (),
) -> list[dict]:
    rows = doc.get(key)
    if not isinstance(rows, list):
        problems.append(f"{key} must be a list")
        return []
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or not set(fields) <= set(row) <= set(fields) | set(optional) or any(
            not isinstance(row[k], str) or not row[k].strip() for k in fields
        ) or any(not isinstance(row[k], bool) for k in optional if k in row):
            problems.append(f"{key}[{i}] must be an object with exactly non-empty string {list(fields)}"
                            + (f" and optionally boolean {list(optional)}" if optional else ""))
    return rows


def _head_sha(root: Path) -> str:
    """The 40-hex commit `HEAD` names under `root` (`git_state.head_sha`, no spawn); empty when unresolvable."""
    try:
        sha = head_sha(root)
    except (OSError, ValueError):
        return ""
    return sha if sha and _SHA.fullmatch(sha) else ""


def _pin_and_prune(doc: dict, root: Path) -> dict:
    """`doc` with each `bearing: false` findings row dropped, `bearing` removed from the rest, and every unpinned cite that
    is an existing repo file pinned `@<HEAD sha>`; `doc` itself when nothing changes."""
    rows = doc["findings"]
    if not any("bearing" in r or not _PIN.search(r["cite"]) for r in rows):
        return doc
    sha = _head_sha(root)
    kept = []
    for row in rows:
        if row.get("bearing") is False:
            continue
        row = {k: v for k, v in row.items() if k != "bearing"}
        cite = row["cite"].strip()
        bare = _LINE_SUFFIX.sub("", cite)
        if sha and not _PIN.search(cite) and not _URL.match(cite) and not any(c.isspace() for c in bare) and bare and (
            _exists_in_repo(bare, root)
        ):
            row["cite"] = f"{cite}@{sha}"
        kept.append(row)
    return doc if kept == rows else {**doc, "findings": kept}


def _exists_in_repo(text: str, root: Path) -> bool:
    """True when `text` is a file under `root` (no parent traversal)."""
    path = Path(text)
    if ".." in path.parts:
        return False
    full = path if path.is_absolute() else root / path
    try:
        return full.resolve().is_relative_to(root.resolve()) and full.is_file()
    except (OSError, ValueError):
        return False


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
    required = {"schema", "schema_version", "producer", "sizing", "findings", "thin_corpus"}
    allowed = required | {"rag_degraded", _ue.BAND_PROOF_KEY}
    problems += [f"missing key {k!r}" for k in sorted(required - set(doc))]
    problems += [f"unknown key {k!r}" for k in sorted(set(doc) - allowed)]
    if "rag_degraded" in doc and not (isinstance(doc["rag_degraded"], str) and doc["rag_degraded"].strip()):
        problems.append("rag_degraded must be a non-empty string when present")
    if _ue.BAND_PROOF_KEY in doc:
        proof = doc[_ue.BAND_PROOF_KEY]
        if not isinstance(proof, dict):
            problems.append(f"{_ue.BAND_PROOF_KEY} must be an object when present")
        else:
            if "source" in proof and not isinstance(proof["source"], str):
                problems.append(f"{_ue.BAND_PROOF_KEY}.source must be a string")
            if "bands" in proof and not (isinstance(proof["bands"], list) and all(isinstance(b, str) for b in proof["bands"])):
                problems.append(f"{_ue.BAND_PROOF_KEY}.bands must be a list of strings")
            if "queries" in proof and (isinstance(proof["queries"], bool) or not isinstance(proof["queries"], int)):
                problems.append(f"{_ue.BAND_PROOF_KEY}.queries must be an integer")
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
    findings = _check_rows(doc, "findings", _FINDING_KEYS, problems, optional=("bearing",))
    thin = _check_rows(doc, "thin_corpus", _THIN_KEYS, problems)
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


_BLOCK_SCALAR = re.compile(r"^([ \t]*(?:-[ \t]+)?[A-Za-z_][\w-]*:[ \t]+)(?![\"'\[{|>&*!%@`#])(\S.*?)[ \t]*$")
_BLOCK_INDICATOR = re.compile(r"^([ \t]*)(?:-[ \t]+)?[A-Za-z_][\w-]*:[ \t]*[|>][+-]?\d*[ \t]*(?:#.*)?$")
_FLOW_ENTRY_KV = re.compile(
    r"^((?:[ \t]*#[^\n]*\r?\n)*[ \t]*(?:[\"'][^\"']*[\"']|[A-Za-z_][\w-]*)[ \t]*:[ \t]*)(.*)$",
    re.S,
)


def _double_quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _split_flow_items(inner: str) -> list[str]:
    """Split `inner` of `{...}` on top-level commas outside quotes, nested brackets, and `#` comments."""
    items: list[str] = []
    start = 0
    depth = 0
    quote: Optional[str] = None
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
        elif quote == "'":
            if ch == "'" and i + 1 < n and inner[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                quote = None
        else:
            if ch in ('"', "'"):
                quote = ch
            elif ch == "#" and (i == 0 or inner[i - 1] in " \t\n\r"):
                while i < n and inner[i] != "\n":
                    i += 1
                continue
            elif ch in "{[":
                depth += 1
            elif ch in "}]" and depth > 0:
                depth -= 1
            elif ch == "," and depth == 0:
                items.append(inner[start:i])
                start = i + 1
        i += 1
    items.append(inner[start:])
    merged: list[str] = []
    for item in items:
        has_content = any(ln.strip() and not ln.lstrip().startswith("#") for ln in item.splitlines())
        if merged and has_content and not _FLOW_ENTRY_KV.match(item):
            merged[-1] = merged[-1] + "," + item
        else:
            merged.append(item)
    return merged


def _repair_flow_entry(entry: str) -> str:
    m = _FLOW_ENTRY_KV.match(entry)
    if not m:
        return _repair_flow_mappings(entry)
    prefix, val_part = m.group(1), m.group(2)
    core = val_part.rstrip()
    trail = val_part[len(core):]
    if not core:
        return entry
    if core[0] in "{[":
        return prefix + _repair_flow_mappings(core) + trail
    if core[0] in ("'", '"') or core.startswith("#"):
        return entry
    if (": " in core or ":\t" in core or core.endswith(":")) and " #" not in core:
        return prefix + _double_quote(core) + trail
    return entry


def _repair_flow_mappings(text: str) -> str:
    """Double-quote unquoted scalar values with `: ` or trailing `:` inside `{...}` flow mappings."""
    out: list[str] = []
    i = 0
    n = len(text)
    quote: Optional[str] = None
    while i < n:
        ch = text[i]
        if quote == '"':
            if ch == "\\" and i + 1 < n:
                out.append(text[i:i + 2])
                i += 2
                continue
            out.append(ch)
            if ch == '"':
                quote = None
            i += 1
        elif quote == "'":
            if ch == "'" and i + 1 < n and text[i + 1] == "'":
                out.append("''")
                i += 2
                continue
            out.append(ch)
            if ch == "'":
                quote = None
            i += 1
        else:
            if ch in ('"', "'"):
                quote = ch
                out.append(ch)
                i += 1
            elif ch == "#" and (i == 0 or text[i - 1] in " \t\n\r"):
                nl = text.find("\n", i)
                end = n if nl == -1 else nl + 1
                out.append(text[i:end])
                i = end
            elif ch == "{":
                depth = 1
                j = i + 1
                inner_quote: Optional[str] = None
                while j < n and depth > 0:
                    c = text[j]
                    if inner_quote == '"':
                        if c == "\\" and j + 1 < n:
                            j += 2
                            continue
                        if c == '"':
                            inner_quote = None
                    elif inner_quote == "'":
                        if c == "'" and j + 1 < n and text[j + 1] == "'":
                            j += 2
                            continue
                        if c == "'":
                            inner_quote = None
                    else:
                        if c in ('"', "'"):
                            inner_quote = c
                        elif c == "#" and (j == 0 or text[j - 1] in " \t\n\r"):
                            while j < n and text[j] != "\n":
                                j += 1
                            continue
                        elif c in "{[":
                            depth += 1
                        elif c in "}]":
                            depth -= 1
                    j += 1
                if depth == 0:
                    inner = text[i + 1:j - 1]
                    repaired = ",".join(_repair_flow_entry(item) for item in _split_flow_items(inner))
                    out.append("{" + repaired + "}")
                    i = j
                else:
                    out.append(ch)
                    i += 1
            else:
                out.append(ch)
                i += 1
    return "".join(out)


def _quote_block_scalars(block_text: str) -> str:
    """Double-quote plain block-mapping scalar values whose value holds `: ` or ends with `:`."""
    lines: list[str] = []
    block_indent: Optional[int] = None
    for line in block_text.splitlines():
        if block_indent is not None:
            stripped = line.lstrip(" ")
            if not stripped or len(line) - len(stripped) > block_indent:
                lines.append(line)
                continue
            block_indent = None
        ind = _BLOCK_INDICATOR.match(line)
        if ind:
            block_indent = len(ind.group(1))
            lines.append(line)
            continue
        m = _BLOCK_SCALAR.match(line)
        if m and (": " in m.group(2) or ":\t" in m.group(2) or m.group(2).endswith(":")) and " #" not in m.group(2):
            line = f"{m.group(1)}{_double_quote(m.group(2))}"
        lines.append(line)
    return "\n".join(lines)


def _quote_free_text_scalars(block_text: str) -> str:
    """`block_text` with unquoted `: ` / trailing `:` scalar values in block and flow mappings double-quoted."""
    return _repair_flow_mappings(_quote_block_scalars(block_text))


def _safe_load_yaml(text: str) -> Any:
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        return yaml.safe_load(_quote_free_text_scalars(text))


def _check_section(did: str, confidence: str, text: str, problems: list[str]) -> None:
    m = _FENCE.search(text)
    if not m:
        problems.append(f"{did}: section has no fenced yaml block")
        return
    try:
        block = _safe_load_yaml(m.group(1))
    except yaml.YAMLError as exc:
        problems.append(f"{did}: section yaml does not parse: {exc}; re-asking the stage fixes this")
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
        front = _safe_load_yaml(m.group(1))
    except yaml.YAMLError as exc:
        raise _Bad(f"{BASIS_FILE} front-matter does not parse: {exc}; re-asking the stage fixes this")
    if not isinstance(front, dict):
        raise _Bad(f"{BASIS_FILE} front-matter is not a mapping")
    problems: list[str] = []
    verdict = front.get("verdict")
    if verdict not in _VERDICTS:
        problems.append(f"verdict must be one of {list(_VERDICTS)}")
    if front.get("overall_confidence") not in _CONFIDENCES:
        problems.append(f"overall_confidence must be one of {list(_CONFIDENCES)}")
    decisions = front.get("decisions")
    if not isinstance(decisions, list):
        problems.append("decisions must be a list")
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
        "gap_ids": [], "commissions": [], "thin": [], "findings": [], "carried": [], "skipped": [],
    }
    out.update(fields)
    return out


def _read(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes() if path.is_file() else None
    except OSError:
        return None


_STRAY_SCAN_CAP = 64


def _stray_found(run_dir: Path, expected: Path) -> list[str]:
    """Look for misplaced output in sibling provider directories."""
    hits: list[str] = []
    pre = run_dir / SLOT_PRE_PLANNING
    try:
        if pre.is_symlink():
            return hits
        with scandir(pre) as entries:
            for entry in itertools.islice(entries, _STRAY_SCAN_CAP):
                path = pre / entry.name / FOUND_FILE
                if path != expected and entry.is_dir(follow_symlinks=False) and not path.is_symlink() and path.is_file():
                    hits.append(path.as_posix())
                    if len(hits) == 5:
                        break
    except OSError:
        pass
    return hits


def _missing_found_cause(base: Path, run_dir: Path, root: Path) -> str:
    """Describe the missing output using only bounded checks under the routed root."""
    try:
        if not base.resolve().is_relative_to(root.resolve()):
            return "the provider directory resolves outside the routed repo"
    except (OSError, RuntimeError, ValueError):
        return "the provider directory could not be resolved"
    expected = base / FOUND_FILE
    stray = _stray_found(run_dir, expected)
    if stray:
        return "the file was written elsewhere under the run dir: " + ", ".join(stray)
    if not base.is_dir():
        return "the provider directory does not exist: the agent wrote nothing under it and never created it"
    try:
        with scandir(base) as entries:
            present = sorted(entry.name for entry in itertools.islice(entries, 8))
    except OSError:
        return "the provider directory could not be listed"
    if present:
        return "the provider directory exists but holds no " + FOUND_FILE + "; it holds: " + ", ".join(present)
    return "the provider directory exists and is empty: the agent wrote nothing (an abstain, a refused write, or an early return)"


_REFIRE_REMEDY = "re-fire the pre-planning leg so the provider is dispatched before the gate runs"


def _provider_undispatched(run_dir: Path, plugin: str) -> bool:
    """True only when the run's session holds Workflow journals for the run window and none has a `started` event labelled for `plugin`; any unreadable or unlocatable journal is False."""
    from coordinator_core.usage import run_locate

    try:
        stage = json.loads((run_dir / "run-stage.json").read_text(encoding="utf-8"))
        session_id = stage.get("session_id") if isinstance(stage, dict) else None
        session = run_locate.session_dir_for(session_id) if isinstance(session_id, str) else None
        if session is None:
            return False
        wf_root = session / "subagents" / "workflows"
        floor = run_locate._run_floor(run_dir.name)
        journals = [
            Path(e.path) / "journal.jsonl" for e in scandir(wf_root)
            if e.name.startswith("wf_") and e.is_dir() and (Path(e.path) / "journal.jsonl").is_file()
        ]
        journals = [j for j in journals if floor is None or run_locate._mtime(j) >= floor]
        if not journals:
            return False
        label = f"{SLOT_PRE_PLANNING}:{plugin}"
        needle = f'"{label}"'
        for journal in journals:
            with open(journal, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if needle not in line or '"started"' not in line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict) and event.get("type") == "started" and event.get("label") == label:
                        return False
        return True
    except (OSError, ValueError, RuntimeError, AttributeError):
        return False


def _unproven_bands(found: list[tuple[str, dict, bytes]], root: Path, providers: list[dict]) -> Optional[dict]:
    """A `ue_bands_unsearched` halt when `root` is a UE repo and the UE researcher provider's found doc lacks a valid band-search proof; else `None`."""
    if not _ue.is_ue_repo(root):
        return None
    researchers = _ue.addon_plugins(providers)
    for plugin, doc, _ in found:
        if plugin in researchers:
            if not doc.get("findings") and not doc.get("thin_corpus") and _ue.BAND_PROOF_KEY not in doc:
                return _halt(
                    ac.BELT_CAUSE_OUTPUT_MISSING, plugin,
                    f"{plugin}: research belt returned no research material (belt defect: it did not run or wrote "
                    f"nothing); the {_ue.BAND_PROOF_KEY} check was not reached")
            reason = _ue.band_search_refusal(doc)
            if reason is not None:
                return _halt(ac.BELT_CAUSE_UE_BANDS_UNSEARCHED, plugin, f"{plugin}: {reason}")
    return None


_LINEAGE_FIELDS = ("resumed_from", "adopted_from", "supersedes")


def _run_json(root: Path, run_id: str) -> Optional[dict]:
    for base in (record_homes.home_rel("warp"), "scratch/warp"):
        try:
            data = json.loads((root / base / run_id / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return None


_RUN_STAMP_LEN = len("20261219T040240-e4617b")


def _same_sizing_runs(run_dir: Path, root: Path, sizing: str, cap: int) -> list[str]:
    """Other run ids bound to this run's sizing (its `run.json` `sizing_rel`, else `sizing`), newest stamp first, at most `cap`.
    invariant: read from the bound-run index (`halted_run.bound_runs`), never by listing or statting the run homes.
    Trap: the index holds `state/warp` runs with a stamped id on a dated sizing; its first call per sizing back-fills once."""
    from coordinator_core.ops.dispatch_emit import halted_run

    own = _run_json(root, run_dir.name) or {}
    want = _rel(own.get("sizing_rel") or sizing, root)
    if not want:
        return []
    names = [n for n in halted_run.bound_runs(root, want) if n != run_dir.name and safe_id(n)]
    names.sort(key=lambda n: (n[-_RUN_STAMP_LEN:], n), reverse=True)
    return names[:cap]


def _lineage_runs(run_dir: Path, root: Path, sizing: str = "") -> list[str]:
    """Earlier run ids the run continues (`run.json` resumed_from, adopted_from, supersedes), nearest first, then earlier runs on the same sizing newest first; cycle-safe and capped."""
    lineage = _lineage_chain(run_dir, root)
    extra = [r for r in _same_sizing_runs(run_dir, root, sizing, _lineage_cap()) if r not in lineage]
    return lineage + extra


def _lineage_chain(run_dir: Path, root: Path) -> list[str]:
    cap = _lineage_cap()
    seen = [run_dir.name]
    queue = [run_dir.name]
    while queue and len(seen) <= cap:
        cur = queue.pop(0)
        data = None
        for base in (record_homes.home_rel("warp"), "scratch/warp"):
            try:
                data = json.loads((root / base / cur / "run.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                break
            data = None
        if data is None:
            continue
        for field in _LINEAGE_FIELDS:
            value = data.get(field)
            for prev in value if isinstance(value, list) else [value]:
                if isinstance(prev, str) and safe_id(prev) and prev not in seen:
                    seen.append(prev)
                    queue.append(prev)
    return seen[1:]


def _lineage_cap() -> int:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    return rl.CARRIED_HOP_CAP


def _run_sizings(run_id: str, root: Path) -> set[str]:
    """The run's bound `sizing_rel` and its `earlier_sizings`, each repo-relative; absent or mistyped fields count as none."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    data = _run_json(root, run_id) or {}
    earlier = data.get(rl.EARLIER_SIZINGS_FIELD)
    names = [data.get("sizing_rel"), *(earlier if isinstance(earlier, list) else [])]
    return {r for r in (_rel(s, root) for s in names if isinstance(s, str)) if r}


def _superseded(run_dir: Path, root: Path, sizing: str) -> bool:
    """True when `sizing` is one the run was rebound away from."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    earlier = (_run_json(root, run_dir.name) or {}).get(rl.EARLIER_SIZINGS_FIELD)
    return isinstance(earlier, list) and any(isinstance(s, str) and _rel(s, root) == sizing for s in earlier)


def _own_sizings(run_dir: Path, root: Path, sizing: str) -> set[str]:
    """Every sizing the run or a run it continues was bound to; empty when `sizing` is itself superseded for the run."""
    if _superseded(run_dir, root, sizing):
        return set()
    held = _run_sizings(run_dir.name, root)
    for prev in _lineage_chain(run_dir, root):
        held |= _run_sizings(prev, root)
    return held


def _rekeyed(raw: bytes, sizing: str, held: Callable[[], set[str]], root: Path) -> Optional[bytes]:
    """`raw` unchanged when it names `sizing` or is not a found object with a sizing string (`_check_found` judges it); the document with `sizing` substituted when its sizing is in `held()`; None when it names any other sizing.
    invariant: `held` is called only for a file naming another sizing."""
    if not sizing:
        return raw
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return raw
    named = doc.get("sizing") if isinstance(doc, dict) else None
    if not (isinstance(named, str) and named.strip()) or _rel(named, root) == sizing:
        return raw
    if _rel(named, root) not in held():
        return None
    return (json.dumps({**doc, "sizing": sizing}, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _found_bytes(base: Path, run_dir: Path, plugin: str, root: Path, sizing: str) -> Optional[bytes]:
    """The provider's own found file re-keyed to `sizing` (rewritten when it changed), else the carried lineage file."""
    raw = _read(base / FOUND_FILE)
    if raw is None:
        return _carry_lineage_found(base, run_dir, plugin, root, sizing)
    new = _rekeyed(raw, sizing, lambda: _own_sizings(run_dir, root, sizing), root)
    if new is None or new == raw:
        return raw
    atomic_write_bytes(base / FOUND_FILE, new)
    return new


def _carry_lineage_found(base: Path, run_dir: Path, plugin: str, root: Path, sizing: str = "") -> Optional[bytes]:
    """Copy the nearest lineage or same-sizing run's `pre-planning/<plugin>` found file (re-keyed to `sizing` when it names a sizing this run or the source run held; a candidate naming any other sizing is passed over) and its basis file, when present, into `base`; return the found bytes, else None."""
    own: Optional[set[str]] = None
    stale = _superseded(run_dir, root, sizing)
    for prev in _lineage_runs(run_dir, root, sizing):
        for top in (record_homes.home_rel("warp"), "scratch/warp"):
            src = root / top / prev / SLOT_PRE_PLANNING / plugin
            raw = _read(src / FOUND_FILE)
            if raw is None:
                continue

            def held(prev: str = prev) -> set[str]:
                nonlocal own
                if stale:
                    return set()
                if own is None:
                    own = _own_sizings(run_dir, root, sizing)
                return own | _run_sizings(prev, root)

            raw = _rekeyed(raw, sizing, held, root)
            if raw is None:
                continue
            base.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(base / FOUND_FILE, raw)
            raw_basis = _read(src / BASIS_FILE)
            if raw_basis is not None and _read(base / BASIS_FILE) is None:
                atomic_write_bytes(base / BASIS_FILE, raw_basis)
            return raw
    return None


def _plan_drops_commission(run_dir: Path, plan_text: str, row: dict) -> bool:
    """True when the drafted plan and the run requirements cite the plugin's qualified ids (`plugin/D1`) yet never the
    commission or its decision: the plan was written against the basis and left this commission out.
    invariant: a plan citing no qualified id of the plugin proves nothing and keeps the halt; a bare positional `G<n>` never counts."""
    from coordinator_core.ops.dispatch_emit.research_belt_commission_mark_op import plan_names_commission

    text = plan_text
    req = _read(run_dir / "requirements.md")
    if req:
        text += "\n" + expand_full_text(run_dir.parents[2], req.decode("utf-8", "replace"))
    plugin = re.escape(str(row["plugin"]))
    if not re.search(rf"(?<!\w){plugin}/[A-Za-z]+\d+(?!\w)", text):
        return False
    return not plan_names_commission(text, str(row["id"]), str(row.get("decision_id") or ""))


def _drop_not_needed(
    run_dir: Path, rows: list[dict], plan_text: Optional[str], shared: dict,
) -> list[dict]:
    """`rows` without each commission the plan no longer needs: one marked not_needed whose plan text does not name it
    (no plan text: the mark stands), or, with a drafted plan, one the plan and requirements never reference (auto-marked
    not_needed and recorded in `dispositions.json`). Each dropped row adds a `commission_not_needed` skip and a
    `{id, reason}` entry under `shared["not_needed"]`."""
    from coordinator_core.ops.dispatch_emit.research_belt_commission_mark_op import (
        DISPOSITIONS_FILE, plan_names_commission, read_dispositions,
    )

    marks = read_dispositions(run_dir)
    if not marks and not plan_text:
        return rows
    kept: list[dict] = []
    fresh: dict = {}
    for row in rows:
        key = _question_key(row)
        mark = marks.get(key)
        if mark is None and plan_text and _plan_drops_commission(run_dir, plan_text, row):
            mark = {
                "commission_id": row["id"], "disposition": "not_needed",
                "reason": "the drafted plan cites the basis by qualified id and names neither this commission nor its decision",
                "auto": True, **({"decision_id": row["decision_id"]} if row.get("decision_id") else {}),
            }
            fresh[key] = mark
        if mark is None or plan_names_commission(plan_text or "", row["id"], row.get("decision_id") or ""):
            kept.append(row)
            continue
        reason = str(mark.get("reason") or "")
        shared["skipped"] = [*shared["skipped"], {
            "plugin": row["plugin"], "cause": ac.BELT_SKIP_COMMISSION_NOT_NEEDED,
            "message": f"{row['plugin']}: commission {row['id']} marked not_needed and the plan does not name it: {reason}"}]
        shared["not_needed"] = [*shared.get("not_needed", []), {"id": row["id"], "reason": reason}]
    if fresh:
        target = run_dir / ANSWERS_DIR / DISPOSITIONS_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, (json.dumps({**marks, **fresh}, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return kept


def _pre_planning(
    run_dir: Path, providers: list[dict], sizing: str, research: bool, root: Path, answers: bool = False,
    plan_text: Optional[str] = None,
) -> dict:
    found: list[tuple[str, dict, bytes]] = []
    basis: list[tuple[str, dict, bytes]] = []
    skipped: list[dict] = []
    degraded: set[str] = set()
    own_thin: set[str] = set()
    rag_thin: set[str] = set()
    for p in providers:
        plugin = p["plugin"]
        base = run_dir / SLOT_PRE_PLANNING / plugin
        raw = _found_bytes(base, run_dir, plugin, root, sizing)
        if raw is None and _provider_undispatched(run_dir, plugin):
            remedy = _REFIRE_REMEDY
            return _halt(
                ac.BELT_CAUSE_AGENT_FAILED, plugin,
                f"{plugin}: provider never dispatched: the run journal holds no agent-start for "
                f"{SLOT_PRE_PLANNING}:{plugin}, so the gate ran before dispatch and {FOUND_FILE} cannot exist yet; "
                f"remedy: {remedy}", remedy=remedy, undispatched=True)
        if raw is None:
            cause = _missing_found_cause(base, run_dir, root)
            message = (f"{plugin}: {FOUND_FILE} was not written under {base.relative_to(root).as_posix()}; "
                       f"expected {(base / FOUND_FILE).as_posix()}; {cause}")
            stand_in = {
                "schema": "research-found-material", "schema_version": 1, "producer": str(p.get("agent_type") or ""),
                "sizing": sizing, "findings": [],
                "thin_corpus": [{"topic": "research-found-material", "owner": plugin, "note": f"found_missing: {cause}"}],
            }
            skipped.append({"plugin": plugin, "cause": ac.BELT_SKIP_FOUND_MISSING, "message": message})
            degraded.add(plugin)
            found.append((plugin, stand_in, (json.dumps(stand_in, indent=2, ensure_ascii=False) + "\n").encode("utf-8")))
            continue
        try:
            doc = _check_found(raw, str(p.get("agent_type") or ""), sizing, root)
        except _Bad as exc:
            return _halt(ac.BELT_CAUSE_OUTPUT_MALFORMED, plugin, f"{plugin}: {exc}")
        owed = _belts.owes_basis(p)
        reason = doc.get("rag_degraded") or (
            "findings and thin_corpus are both empty" if owed and not doc["findings"] and not doc["thin_corpus"] else "")
        if doc["thin_corpus"]:
            own_thin.add(plugin)
        if doc.get("rag_degraded"):
            rag_thin.add(plugin)
        pinned = _pin_and_prune(doc, root)
        if pinned is not doc:
            doc = pinned
            raw = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        raw_basis = _read(base / BASIS_FILE) if owed else None
        parsed = None
        if raw_basis is not None:
            try:
                parsed = _check_basis(raw_basis)
            except _Bad as exc:
                if not reason:
                    return _halt(ac.BELT_CAUSE_OUTPUT_MALFORMED, plugin, f"{plugin}: {exc}")
                reason = f"{reason}; {exc}"
        if reason and parsed is None:
            message = f"{plugin}: {reason}"
            skipped.append({"plugin": plugin, "cause": ac.BELT_SKIP_RAG_DEGRADED, "message": message})
            degraded.add(plugin)
            doc = {k: v for k, v in doc.items() if k != "rag_degraded"}
            doc["thin_corpus"] = [*doc["thin_corpus"], {"topic": "project-rag index", "owner": plugin, "note": f"rag_degraded: {reason}"}]
            raw = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        found.append((plugin, doc, raw))
        if parsed is not None:
            basis.append((plugin, parsed, raw_basis))
    owing = [p for p in providers if _belts.owes_basis(p) and p["plugin"] not in degraded]
    if not basis and not research and owing:
        names = ", ".join(p["plugin"] for p in owing)
        return _halt(ac.BELT_CAUSE_OUTPUT_MISSING, names, f"no provider ({names}) wrote {BASIS_FILE}; a building run owes at least one")
    if _ue.addon_plugins(providers) & own_thin:
        unproven = _unproven_bands(found, root, providers)
        if unproven is not None:
            return unproven
    findings = [{**row, "plugin": plugin} for plugin, doc, _ in found for row in doc["findings"]]
    thin_corpus = bool(degraded or rag_thin) or not findings
    decision_ids = [_qualify(pl, d) for pl, b, _ in basis for d in b["sections"]]
    low = [_qualify(pl, d) for pl, b, _ in basis for d in b["low"]]
    commissions = [
        {**c, "id": _qualify(pl, str(c["id"])), "plugin": pl,
         **({"decision_id": _qualify(pl, str(c["decision_id"]))} if c.get("decision_id") is not None else {})}
        for pl, b, _ in basis for c in b["commissions"]
    ]
    shared = dict(
        decision_ids=decision_ids, low_confidence_ids=low, gap_ids=[c["id"] for c in commissions],
        commissions=commissions, thin=_thin_rows(found), findings=findings, skipped=skipped,
    )
    if research or not (low or commissions):
        return _reply(VERDICT_OK, written=_publish(run_dir, found, basis, sizing, root), **shared)
    leg_rows = _leg_rows(basis, commissions)
    carried = _carried(leg_rows, sizing, run_dir, root)
    carried_ids = {c["id"] for c in carried}
    rows = [r for r in leg_rows if r["id"] not in carried_ids]
    waived = _lane_waived(rows, own_thin, root)
    if waived:
        waived_ids = {r["id"] for r in waived}
        rows = [r for r in rows if r["id"] not in waived_ids]
        shared["skipped"] = [*skipped, *(
            {"plugin": pl, "cause": ac.BELT_SKIP_RAG_DEGRADED, "message": (
                f"{pl}: the index health record reports the semantic lane degraded or mid-index; thin_corpus commissions "
                f"{sorted(r['id'] for r in waived if r['plugin'] == pl)} waived, not answered")}
            for pl in sorted({r["plugin"] for r in waived}))]
        shared["waived"] = [{"id": r["id"], "plugin": r["plugin"], "reason": "lane_degraded"} for r in waived]
    if not rows:
        return _reply(VERDICT_OK, written=_publish(run_dir, found, basis, sizing, root, carried=carried), carried=carried, **shared)
    shared["commissions"] = rows
    shared["gap_ids"] = [r["id"] for r in rows]
    if not answers:
        if thin_corpus:
            found = _fold_commissions(found, rows, skipped)
            return _reply(
                VERDICT_OK, written=_publish(run_dir, found, basis, sizing, root, carried=carried), carried=carried,
                **{**shared, "commissions": [], "gap_ids": [], "thin": _thin_rows(found)})
        prior, rows = _answered_by_question(run_dir, rows, root, sizing)
        rows = _drop_not_needed(run_dir, rows, plan_text, shared)
        if not rows:
            written = _publish(run_dir, found, basis, sizing, root, prior, carried)
            return _reply(
                VERDICT_OK, written=written, answered_ids=[r["id"] for r, _ in prior],
                answers_dir=(run_dir / ANSWERS_DIR).relative_to(root).as_posix(), carried=carried,
                **{**shared, "commissions": [], "gap_ids": []})
        shared["commissions"] = rows
        shared["gap_ids"] = [r["id"] for r in rows]
        _clear_answers(run_dir, rows)
        _record_issued(run_dir, rows)
        return _reply(VERDICT_RESEARCH_LEG, carried=carried, **shared)
    answered, missing = _read_answers(run_dir, rows, root, sizing)
    missing = _drop_not_needed(run_dir, missing, plan_text, shared)
    if missing:
        local = [r for r in missing if _repo_local(r, root)]
        missing = [r for r in missing if r not in local]
        if missing:
            unproven = _unproven_bands(found, root, providers)
            if unproven is not None:
                return unproven
        if thin_corpus:
            found = _fold_commissions(found, missing, skipped)
            missing = []
        if local:
            found = _fold_commissions(found, local, skipped, ac.BELT_SKIP_COMMISSION_REPO_LOCAL)
        if not missing:
            written = _publish(run_dir, found, basis, sizing, root, answered, carried)
            return _reply(
                VERDICT_OK, written=written, answered_ids=[r["id"] for r, _ in answered],
                answers_dir=(run_dir / ANSWERS_DIR).relative_to(root).as_posix(), carried=carried,
                **{**shared, "commissions": [], "gap_ids": [], "thin": _thin_rows(found)})
        if _inherited_unissued(run_dir, missing, root, sizing):
            shared["commissions"] = missing
            shared["gap_ids"] = [r["id"] for r in missing]
            _clear_answers(run_dir, missing)
            _record_issued(run_dir, missing)
            return _reply(VERDICT_RESEARCH_LEG, carried=carried, **shared)
        ids = [r["id"] for r in missing]
        _clear_answers(run_dir, [r for r in missing if _issued_elsewhere(run_dir, r)])
        _record_issued(run_dir, missing)
        text = f"{ac.BELT_COMMISSIONS_UNANSWERED}: {ids}"
        paths = [p.relative_to(root).as_posix() for p in (_answer_path(run_dir, i) for i in ids) if p is not None]
        next_action = (
            f"write the research-answer file for each unanswered commission ({', '.join(paths)}), "
            "then re-stage with research_belt_answers=true")
        unanswered = [{"id": r["id"], "plugin": r["plugin"], "question": str(r.get("question") or "")} for r in missing]
        written = _publish(run_dir, found, basis, sizing, root, answered, carried, unanswered)
        return _reply(
            VERDICT_OK, written=written, answered_ids=[r["id"] for r, _ in answered],
            answers_dir=(run_dir / ANSWERS_DIR).relative_to(root).as_posix(), carried=carried,
            **{**shared, "commissions": [], "gap_ids": [], "unanswered": unanswered, "flag": text,
               "flag_cause": ac.BELT_CAUSE_KNOWLEDGE_GAP, "next_action": next_action})
    written = _publish(run_dir, found, basis, sizing, root, answered, carried)
    answers_dir = (run_dir / ANSWERS_DIR).relative_to(root).as_posix()
    return _reply(
        VERDICT_OK, written=written, answered_ids=[r["id"] for r, _ in answered], answers_dir=answers_dir,
        carried=carried, **shared)


def _carry_only(run_dir: Path, providers: list[dict], sizing: str, root: Path) -> dict:
    """`carried` with the published run-level `found_path` when every provider's found file (its own, else a lineage or same-sizing run's) validates; else a typed `gap`."""
    gap = _reply(VERDICT_GAP, cause=GAP_NO_PRIOR_FOUND, message="no prior found material for this run's sizing")
    if not providers:
        return gap
    found: list[tuple[str, dict, bytes]] = []
    for p in providers:
        plugin = p["plugin"]
        base = run_dir / SLOT_PRE_PLANNING / plugin
        raw = _found_bytes(base, run_dir, plugin, root, sizing)
        if raw is None:
            return gap
        try:
            doc = _check_found(raw, str(p.get("agent_type") or ""), sizing, root)
        except _Bad as exc:
            return _reply(VERDICT_GAP, cause=GAP_NO_PRIOR_FOUND, message=f"{plugin}: {exc}")
        pinned = _pin_and_prune(doc, root)
        if pinned is not doc:
            doc = pinned
            raw = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        found.append((plugin, doc, raw))
    written = _publish(run_dir, found, [], sizing, root)
    return _reply(VERDICT_CARRIED, found_path=written[0], written=written)


def _thin_rows(found: list[tuple[str, dict, bytes]]) -> list[dict]:
    """The providers' `thin_corpus` rows, each tagged with its `plugin`."""
    return [{**row, "plugin": plugin} for plugin, doc, _ in found for row in doc["thin_corpus"]]


_REPO_PHRASE = re.compile(r"\b(?:(?:in|from) the repo(?:sitory)?|this repo(?:sitory)?|repo's own)\b", re.IGNORECASE)
_CODE_IDENT = re.compile(r"(?<![\w/.])[A-Za-z]+(?:_[A-Za-z0-9]+)+(?![\w/])")
_BARE_FILE = re.compile(r"(?<![\w/.-])[\w-]+\.(?:py|md|json|ya?ml|toml|ini|txt|sh|ps1|[jt]sx?|cpp|h|hpp|cs)\b(?![/\w])")
_DESIGN_QUESTION = re.compile(r"\b(?:how should|should (?:we|this|the)|what should)\b", re.IGNORECASE)


def _repo_local(row: dict, root: Path) -> bool:
    """True when commission `row` is answerable from the asking repo: no URL source or question token, not a design question, and the question names the repo, a code identifier (snake_case symbol), a bare source filename, or a file that exists under `root`."""
    question = str(row.get("question") or "")
    sources = _suggested(row)
    tokens = _source_tokens(question)
    if any(_URL.match(s) for s in (*sources, *tokens)) or "://" in question or _DESIGN_QUESTION.search(question):
        return False
    return bool(
        _REPO_PHRASE.search(question) or _CODE_IDENT.search(question) or _BARE_FILE.search(question)
        or any(_exists_in_repo(t, root) for t in (*tokens, *sources)))


def _fold_commissions(
    found: list[tuple[str, dict, bytes]], rows: list[dict], skipped: list[dict], cause: str = ac.BELT_SKIP_COMMISSION_UNANSWERED,
) -> list[tuple[str, dict, bytes]]:
    """`found` with each open commission in `rows` added as a thin row of its plugin's doc, and one `cause` skip per plugin appended to `skipped`."""
    folded = []
    for plugin, doc, raw in found:
        mine = [r for r in rows if r["plugin"] == plugin]
        if mine:
            doc = {**doc, "thin_corpus": [
                *doc["thin_corpus"],
                *({"topic": r["id"], "owner": plugin, "note": f"{cause}: {r['question']}"} for r in mine)]}
            raw = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            ids = [r["id"] for r in mine]
            message = (
                f"{plugin}: open commissions {ids} are repo-local; carried as thin rows, run proceeds"
                if cause == ac.BELT_SKIP_COMMISSION_REPO_LOCAL
                else f"{plugin}: the corpus is too thin to answer open commissions {ids}; carried as thin rows")
            skipped.append({"plugin": plugin, "cause": cause, "message": message})
        folded.append((plugin, doc, raw))
    return folded


class _Bases(NamedTuple):
    """Settings-home facts a source resolves against: UE `engine_roots` and corpus-store `bands`."""

    engine_roots: tuple[Path, ...] = ()
    bands: frozenset[str] = frozenset()


def _toml(path: Path) -> dict:
    try:
        with open(path, "rb") as fh:
            doc = tomllib.load(fh)
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _search_bases() -> _Bases:
    """Engine roots from `machine-local/unreal.local.toml`, band names from `example-retrieval-repo/band-file-literal/`; empty when unreadable."""
    try:
        home = settings_home()
    except (OSError, ValueError, RuntimeError):
        return _Bases()
    unreal = _toml(home / "machine-local" / "unreal.local.toml").get("unreal")
    unreal = unreal if isinstance(unreal, dict) else {}
    engines = unreal.get("engines")
    nodes = [unreal] + [e for e in (engines.values() if isinstance(engines, dict) else ()) if isinstance(e, dict)]
    raw = [n.get(k) for n in nodes for k in ("install_root", "engine_root", "root", "source_root")]
    roots = tuple(dict.fromkeys(Path(v.strip()) for v in raw if isinstance(v, str) and v.strip()))
    try:
        names = [p.name for p in (home / "project-rag" / "band-file-literal").iterdir()]
    except OSError:
        names = []
    return _Bases(roots, frozenset(m.group(1) for n in names if (m := _BAND_STORE.match(n))))


def _exists(text: str, root: Path, engine_roots: tuple[Path, ...]) -> bool:
    """True when `text` (a trailing `:line[:col]` dropped) is an existing path under `root` or an engine root."""
    for cand in dict.fromkeys((text, _LINE_SUFFIX.sub("", text))):
        try:
            path = Path(cand)
            if ".." in path.parts:
                continue
            if path.is_absolute():
                if path.exists() and any(path.resolve().is_relative_to(base.resolve()) for base in (root, *engine_roots)):
                    return True
            elif any((base / path).exists() for base in (root, *engine_roots)):
                return True
        except (OSError, ValueError):
            continue
    return False


def _reachable_text(text: str, root: Path, bases: _Bases) -> bool:
    """True when `text` is a URL, a corpus band (a store name, or one plus a `_<slice>` suffix), or an existing path."""
    text = text.strip()
    if not text:
        return False
    return bool(_URL.match(text)) or any(text == b or text.startswith(b + "_") for b in bases.bands) or _exists(
        text, root, bases.engine_roots)


def _suggested(commission: dict) -> list[str]:
    """The `suggested_sources` entries of `commission` as strings."""
    sources = commission.get("suggested_sources")
    out = []
    for src in sources if isinstance(sources, list) else [sources]:
        out.append(str(src.get("url") or src.get("path") or src.get("band") or "") if isinstance(src, dict) else str(src or ""))
    return [s.strip() for s in out if s.strip()]


def _source_tokens(text: str) -> set[str]:
    """URL and path-shaped tokens of `text` (a URL, or a slashed token with a file extension or two slashes), a `:line` suffix dropped."""
    out = set()
    for m in _SOURCE_TOKEN.finditer(text):
        tok = _LINE_SUFFIX.sub("", m.group(0).rstrip(".,;:"))
        last = tok.rsplit("/", 1)[-1]
        if "://" in tok or re.search(r"\.\w+$", last) or tok.count("/") >= 2:
            out.add(tok)
    return out


def _run_context(sizing: str, run_dir: Path, root: Path) -> tuple[list[str], set[str], str]:
    """`(context paths of the run's sizing, source tokens of the `## Revise notes` of the run's requirements.md, that section's text)`."""
    try:
        paths = [_rel(p, root).rstrip("/") for p in read_em_context_paths(yaml.safe_load((root / sizing).read_text(encoding="utf-8")))] if sizing else []
    except (OSError, ValueError, AttributeError, TypeError, yaml.YAMLError):
        paths = []
    raw = _read(run_dir / "requirements.md")
    notes = _REVISE_NOTES.search(raw.decode("utf-8", errors="replace")) if raw else None
    text = expand_full_text(root, notes.group(1)) if notes else ""
    return [p for p in paths if p], _source_tokens(text), text


def _note_answer(notes: str, commission_id: str) -> Optional[list[str]]:
    """The cites (URL/path tokens) of the revise-note entries that name `commission_id`, qualified or by its bare id (empty when the naming entries carry none); None when no entry names it."""
    bare = commission_id.split("/", 1)[-1]
    named = re.compile(
        rf"(?<![\w/-])(?:{re.escape(commission_id)}|{re.escape(bare)})(?![\w-])")
    cites: list[str] = []
    hit = False
    for entry in re.split(r"\n\s*\n|\n(?=[ \t]*(?:[-*]|\d+[.)])[ \t])", notes):
        if named.search(entry):
            hit = True
            cites.extend(t for t in sorted(_source_tokens(entry)) if t not in cites)
    return cites if hit else None


def _carried(commissions: list[dict], sizing: str, run_dir: Path, root: Path) -> list[dict]:
    """`{id, sources, via}` per commission a building run already holds a source for: a `suggested_sources` entry that is
    reachable, a URL/path in the commission that is one of the run's context paths (or sits under one) or is cited in its revise notes,
    or a revise-note entry that names the commission id (with no cite it clears the commission as `revise_note_degraded`, no source held)."""
    if not commissions:
        return []
    bases = _search_bases()
    ctx_paths, note_tokens, notes = _run_context(sizing, run_dir, root)
    ue = _ue.is_ue_repo(root)
    out = []
    for c in commissions:
        suggested = _suggested(c)
        reach = [s for s in suggested if _reachable_text(s, root, bases) and not (ue and _URL.match(s.strip()))]
        if reach:
            out.append({"id": c["id"], "sources": reach, "via": "reachable"})
            continue
        toks = sorted(t for t in _source_tokens(" ".join([*suggested, str(c.get("question") or "")])) if not (ue and "://" in t))
        ctx = [t for t in toks if any(_rel(t, root) == p or _rel(t, root).startswith(p + "/") for p in ctx_paths)]
        note = [t for t in toks if t in note_tokens]
        if ctx or note:
            out.append({"id": c["id"], "sources": ctx + [t for t in note if t not in ctx], "via": "context" if ctx else "revise_notes"})
            continue
        answer = _note_answer(notes, str(c["id"])) if notes else None
        if answer:
            out.append({"id": c["id"], "sources": answer, "via": "revise_notes"})
        elif answer is not None:
            out.append({"id": c["id"], "sources": [], "via": VIA_NOTE_DEGRADED})
    return out


def _lane_waived(rows: list[dict], thin_plugins: set[str], root: Path) -> list[dict]:
    """The `rows` whose provider raised a thin_corpus row while project_health judges the semantic lane degraded or mid-index; one health read, none when no row qualifies."""
    cand = [r for r in rows if r.get("plugin") in thin_plugins]
    if not cand:
        return []
    from coordinator_core.ops.dispatch_emit.stage_rag_gate_op import _semantic_lane_down

    try:
        return cand if _semantic_lane_down(str(root)) else []
    except Exception:  # noqa: BLE001 - an unreadable health record is not a waiver
        return []


def _gaps_text(section: str) -> str:
    """The `gaps` string of a section's fenced yaml block, or empty."""
    m = _FENCE.search(section)
    try:
        block = _safe_load_yaml(m.group(1)) if m else None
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


def _bare_id(commission_id: str) -> str:
    """The commission id without its plugin namespace (`plugin/G1` -> `G1`); the file name `plugin__G1.json` fixes which commission a bare id answers."""
    return commission_id.split("/", 1)[-1]


def _clear_answers(run_dir: Path, rows: list[dict]) -> None:
    """Remove each commission's answer file so only an answer written after this `research_leg` reply can satisfy the regate."""
    for row in rows:
        path = _answer_path(run_dir, row["id"])
        if path is not None:
            path.unlink(missing_ok=True)


ISSUED_FILE = "issued.json"
BY_QUESTION_DIR = "by-question"


def _question_key(row: dict) -> str:
    """A commission's identity across passes: its question, whitespace- and case-folded, hashed.
    invariant: a belt pass renumbers commission ids (`G<n>` is positional), so an id never identifies a question."""
    text = " ".join(str(row.get("question") or "").split()).casefold()
    return hashlib.sha256(f"{row.get('plugin') or ''}\n{text}".encode("utf-8")).hexdigest()[:16]


def _issued(run_dir: Path) -> dict:
    return _issued_at(run_dir / ANSWERS_DIR)


def _issued_at(answers_dir: Path) -> dict:
    raw = _read(answers_dir / ISSUED_FILE)
    try:
        doc = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        doc = {}
    return doc if isinstance(doc, dict) else {}


def _record_issued(run_dir: Path, rows: list[dict]) -> None:
    """Record, per commission id, the question it was issued for, so an answer filed under that id is read against it."""
    issued = {**_issued(run_dir), **{r["id"]: _question_key(r) for r in rows}}
    (run_dir / ANSWERS_DIR).mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(run_dir / ANSWERS_DIR / ISSUED_FILE, (json.dumps(issued, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def _issued_elsewhere(run_dir: Path, row: dict, issued: Optional[dict] = None) -> bool:
    """Whether `row`'s id was last issued for a different question: its answer file answers that one, not this."""
    held = (_issued(run_dir) if issued is None else issued).get(row["id"])
    return isinstance(held, str) and held != _question_key(row)


def _answer_doc(raw: Optional[bytes], ids: Optional[tuple[str, ...]]) -> Optional[dict]:
    """The parsed answer when it is a valid `research-answer` (naming one of `ids`, when given), else None."""
    try:
        doc = json.loads(raw.decode("utf-8")) if raw else None
    except (ValueError, UnicodeDecodeError):
        return None
    cites = doc.get("cites") if isinstance(doc, dict) else None
    valid = (
        isinstance(doc, dict) and doc.get("schema") == ANSWER_SCHEMA
        and (ids is None or doc.get("commission_id") in ids)
        and isinstance(doc.get("answer"), str) and doc["answer"].strip()
        and isinstance(cites, list) and bool(cites)
        and all(isinstance(c, str) and c.strip() for c in cites)
    )
    return doc if valid else None


def _descendant_runs(run_dir: Path, root: Path) -> list[str]:
    """Run ids that continue this run, nearest first, found by following each run's forward pointers (its `run.json`
    `successor_runs` / `continued_by`, its `halted.json` `superseded_by` and `superseded_evidence.successor`) from `run_dir`;
    reads only the chain's own records, cycle-safe and capped."""
    cap = _lineage_cap()
    seen = [run_dir.name]
    queue = [run_dir.name]
    while queue and len(seen) <= cap:
        for child in _forward_pointers(root, queue.pop(0)):
            if child not in seen and len(seen) <= cap:
                seen.append(child)
                queue.append(child)
    return seen[1:]


def _forward_pointers(root: Path, run_id: str) -> list[str]:
    """Run ids `run_id`'s own records name as its successors."""
    found: list[Any] = []
    for base in (record_homes.home_rel("warp"), "scratch/warp"):
        for name, pick in (
            ("run.json", lambda d: [d.get("continued_by"), *(d["successor_runs"] if isinstance(d.get("successor_runs"), list) else [])]),
            ("halted.json", lambda d: [d.get("superseded_by"), (d.get("superseded_evidence") or {}).get("successor")
                                       if isinstance(d.get("superseded_evidence"), dict) else None]),
        ):
            try:
                data = json.loads((root / base / run_id / name).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                found.extend(pick(data))
    return [r for r in dict.fromkeys(found) if isinstance(r, str) and safe_id(r)]


def _answer_dirs(run_dir: Path, root: Path, sizing: str) -> list[Path]:
    """This run's answers dir, then each lineage or same-sizing run's nearest first, then each descendant run's (a refire that resolves back to its parent still sees what the child answered)."""
    dirs = [run_dir / ANSWERS_DIR]
    runs = _lineage_runs(run_dir, root, sizing)
    runs += [r for r in _descendant_runs(run_dir, root) if r not in runs]
    for prev in runs:
        dirs.extend(root / top / prev / ANSWERS_DIR for top in (record_homes.home_rel("warp"), "scratch/warp"))
    return dirs


def _inherited_unissued(run_dir: Path, rows: list[dict], root: Path, sizing: str) -> list[dict]:
    """Rows whose question a lineage run issued but this run never did: their research leg never ran here."""
    own = set(_issued(run_dir).values())
    parents: set[str] = set()
    for prev in _lineage_runs(run_dir, root, sizing):
        for top in (record_homes.home_rel("warp"), "scratch/warp"):
            parents.update(v for v in _issued(root / top / prev).values() if isinstance(v, str))
    return [r for r in rows if _question_key(r) not in own and _question_key(r) in parents]


def _answer_by_issued_id(dirs: list[Path], key: str) -> Optional[bytes]:
    """The raw valid answer in an id file of one of `dirs` whose `issued.json` entry records `key` as the question it was issued for, else None.
    A precursor's answer never mirrored to `by-question/` is still found: `issued.json` ties the id file to its question."""
    for d in dirs:
        for cid, held in _issued_at(d).items():
            if held != key:
                continue
            safe = cid.replace("/", "__")
            raw = _read(d / f"{safe}.json") if safe_id(safe) else None
            if raw is not None and _answer_doc(raw, (cid, _bare_id(cid))) is not None:
                return raw
    return None


def _answered_by_question(
    run_dir: Path, rows: list[dict], root: Path, sizing: str,
) -> tuple[list[tuple[dict, dict]], list[dict]]:
    """`(row, answer doc)` for each row whose question this run or its lineage already answered, and the rest."""
    answered: list[tuple[dict, dict]] = []
    rest: list[dict] = []
    dirs = _answer_dirs(run_dir, root, sizing)
    for row in rows:
        key = _question_key(row)
        raw = next((r for r in (_read(d / BY_QUESTION_DIR / f"{key}.json") for d in dirs) if r is not None), None)
        doc = _answer_doc(raw, None)
        if doc is None:
            raw = _answer_by_issued_id(dirs, key)
            doc = _answer_doc(raw, None)
        if doc is None:
            rest.append(row)
            continue
        if not (run_dir / ANSWERS_DIR / BY_QUESTION_DIR / f"{key}.json").is_file():
            (run_dir / ANSWERS_DIR / BY_QUESTION_DIR).mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(run_dir / ANSWERS_DIR / BY_QUESTION_DIR / f"{key}.json", raw)
        answered.append((row, doc))
    return answered, rest


def issued_commissions_answered(run_dir: Path, root: Path, sizing: str) -> bool:
    """True when `run_dir` issued at least one commission and each is settled: a valid answer (its id file, or the
    by-question file for its issued question in this run or its lineage) or a not_needed mark. False with nothing issued."""
    issued = _issued(run_dir)
    if not issued:
        return False
    dirs = _answer_dirs(run_dir, root, sizing)
    for cid, key in issued.items():
        path = _answer_path(run_dir, cid)
        if path is not None and _answer_doc(_read(path), (cid, _bare_id(cid))) is not None:
            continue
        if not isinstance(key, str) or not any(
            _answer_doc(_read(d / BY_QUESTION_DIR / f"{key}.json"), None) is not None or _marked_not_needed(d, key)
            for d in dirs
        ):
            return False
    return True


def _marked_not_needed(answers_dir: Path, key: str) -> bool:
    """True when `answers_dir/dispositions.json` records question `key` as not_needed: a settled commission."""
    raw = _read(answers_dir / "dispositions.json")
    try:
        doc = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        return False
    mark = doc.get(key) if isinstance(doc, dict) else None
    return isinstance(mark, dict) and mark.get("disposition") == "not_needed"


def _read_answers(
    run_dir: Path, rows: list[dict], root: Optional[Path] = None, sizing: str = "",
) -> tuple[list[tuple[dict, dict]], list[dict]]:
    """`(row, answer doc)` for each commission with a valid answer, and the rows without one.

    An answer is its id's file in this run, unless that id was last issued for a different question,
    else one filed for the same question by this run or its lineage (`by-question/<key>.json`). Each
    accepted id-file answer is also kept under its question key, so a refire that renumbers finds it."""
    issued = _issued(run_dir)
    answered: list[tuple[dict, dict]] = []
    missing: list[dict] = []
    for row in rows:
        path = _answer_path(run_dir, row["id"])
        raw = _read(path) if path is not None else None
        doc = None if _issued_elsewhere(run_dir, row, issued) else _answer_doc(raw, (row["id"], _bare_id(row["id"])))
        if doc is not None:
            key = _question_key(row)
            (run_dir / ANSWERS_DIR / BY_QUESTION_DIR).mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(run_dir / ANSWERS_DIR / BY_QUESTION_DIR / f"{key}.json", raw)
            answered.append((row, doc))
        else:
            missing.append(row)
    if missing and root is not None:
        prior, missing = _answered_by_question(run_dir, missing, root, sizing)
        answered.extend(prior)
    return answered, missing


def _answers_section(answered: list[tuple[dict, dict]]) -> str:
    """The `## Research answers` section: one `###` entry per commission id with its answer and cites."""
    parts = ["## Research answers\n"]
    for row, doc in answered:
        cites = "\n".join(f"- {c.strip()}" for c in doc["cites"])
        parts.append(f"### {row['id']}\n\n{doc['answer'].strip()}\n\nCites:\n{cites}\n")
    return "\n".join(parts)


def _sources_section(carried: list[dict]) -> str:
    """The `## Commission sources` section: one `###` entry per carried commission id with the sources the run already holds."""
    parts = ["## Commission sources\n"]
    for row in carried:
        held = "\n".join(f"- {s}" for s in row["sources"]) or "- none held: proceeding degraded on a revise note naming this commission"
        parts.append(f"### {row['id']}\n\n{held}\n")
    return "\n".join(parts)


def _unanswered_section(unanswered: list[dict]) -> str:
    """The `## Unanswered commissions` section: one `###` entry per commission the research leg left unanswered, flagged for the run, not halted."""
    parts = ["## Unanswered commissions\n"]
    for row in unanswered:
        parts.append(f"### {row['id']}\n\n{row['question'].strip() or 'no question recorded'}\n")
    return "\n".join(parts)


def _publish(
    run_dir: Path, found: list, basis: list, sizing: str, root: Path, answered: Optional[list] = None,
    carried: Optional[list] = None, unanswered: Optional[list] = None,
) -> list[str]:
    """Write the run-level files through the atomic primitive: byte copies for one file, a merge for several; `answered` appends the research-answers section to the basis, `carried` the commission-sources section, `unanswered` the flagged-commissions section."""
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
        if carried:
            basis_bytes += ("\n" + _sources_section(carried)).encode("utf-8")
        if unanswered:
            basis_bytes += ("\n" + _unanswered_section(unanswered)).encode("utf-8")
        atomic_write_bytes(run_dir / BASIS_FILE, basis_bytes)
        written.append((run_dir / BASIS_FILE).relative_to(root).as_posix())
    return written


def ensure_run_basis(run_dir: Path, root: Path) -> Optional[str]:
    """Publish the staged providers' corpus-basis.md to `run_dir` when it holds none; return its repo-relative path, else None.

    Merges only the conforming `pre-planning/<plugin>/corpus-basis.md` files (sorted by plugin): no research-answers or
    commission-sources section, and no gate judgement. An existing run-level file is never touched; a malformed or
    unreadable staged basis is skipped and nothing is raised.
    """
    try:
        target = run_dir / BASIS_FILE
        if target.exists():
            return None
        base = run_dir / SLOT_PRE_PLANNING
        if not base.is_dir():
            return None
        parts: list[tuple[str, dict]] = []
        for plugin_dir in sorted(p for p in base.iterdir() if p.is_dir()):
            raw = _read(plugin_dir / BASIS_FILE)
            if raw is None:
                continue
            try:
                parts.append((plugin_dir.name, _check_basis(raw)))
            except _Bad:
                continue
        if not parts:
            return None
        rel = target.relative_to(root).as_posix()
        atomic_write_bytes(target, _merge_basis(parts))
        return rel
    except (OSError, ValueError):
        return None


CLASS_BELT_SELF = "belt_self"
CLASS_DIFF = "diff"


def _finding_class(line: str) -> str:
    """`belt_self` for a line about the research material (a missing sha pin, a non-bearing cite, a probe not run), else `diff`."""
    return CLASS_BELT_SELF if _BELT_SELF.search(line) else CLASS_DIFF


def _halts(kind: str, line: str, ue_diff: bool = True) -> bool:
    """Whether the fixer route (the `findings` of the workflow's `research_belt` report) must act on this row. True for a diff-class MISS, or a diff-class FINDING that names an undisclosed unsourced claim and carries no minor/disclosed label; never when `ue_diff` is false."""
    if not ue_diff or _finding_class(line) == CLASS_BELT_SELF:
        return False
    if kind == "MISS":
        return True
    return not _NON_HALTING_LABEL.search(line) and bool(_UNSOURCED_UE_CLAIM.search(line))


def _read_aligner_report(path: Path) -> bytes:
    """Read a regular report file, preserving absence and other I/O errors."""
    if not stat.S_ISREG(path.stat().st_mode):
        raise OSError(f"{path} is not a regular file")
    return path.read_bytes()


def _end_of_run(
    run_dir: Path, providers: list[dict], root: Path, writes: Sequence[str] = (), *, mandatory: bool = False,
) -> dict:
    known = [w for w in writes if w.strip()]
    ue_diff = not known or _belts.writes_touch_ue_surface(known, root)
    findings: list[dict] = []
    headers_skipped = 0
    for p in providers:
        plugin = p["plugin"]
        path = run_dir / SLOT_END_OF_RUN / f"{plugin}.md"
        try:
            raw = _read_aligner_report(path)
        except FileNotFoundError:
            if mandatory:
                return _halt(ac.BELT_CAUSE_OUTPUT_MISSING, plugin, f"{plugin}: report {path.relative_to(root).as_posix()} is missing")
            raw = None
        except OSError:
            if mandatory:
                return _halt(ac.BELT_CAUSE_AGENT_FAILED, plugin, f"{plugin}: report {path.relative_to(root).as_posix()} is unreadable")
            raw = None
        text = (raw or b"").decode("utf-8", errors="replace")
        rubric = [(m.group(1), line.strip()) for line in text.splitlines() if (m := _RUBRIC.search(line))]
        if not rubric:
            first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
            why = ("is missing" if raw is None else "is empty" if not text.strip()
                   else f"holds no PASS, FINDING or MISS line; first line: {first[:160]!r}")
            return _halt(ac.BELT_CAUSE_OUTPUT_MALFORMED, plugin, f"{plugin}: report {path.relative_to(root).as_posix()} {why}")
        headers_skipped += sum(1 for kind, line in rubric if kind != "PASS" and line.lstrip().startswith("#"))
        findings += [{"plugin": plugin, "kind": kind, "text": line, "class": _finding_class(line),
                      "halting": _halts(kind, line, ue_diff)}
                     for kind, line in rubric if kind != "PASS" and not line.lstrip().startswith("#")]
    return _reply(VERDICT_OK, findings=findings, headers_skipped=headers_skipped)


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


def _mandatory_miss(slot: str, rows: list[dict], mandatory: Any) -> Optional[dict]:
    """The `declaration_missing` halt when `slot` is in `mandatory` (the run's mandatory slots) and no provider reached the gate."""
    miss = _mandatory.missing_mandatory(mandatory, {slot: rows})
    if not any(s == slot for s, _ in miss):
        return None
    return _halt(
        _mandatory.CAUSE_DECLARATION_MISSING, None,
        f"a UE repo run owes a {slot} research belt: no installed plugin declares a {slot} agent",
        slot=slot,
    )


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Validate required research-belt output and record pipeline halts.

    Input: run_id, slot (pre-planning or end-of-run), providers, sizing, and optional research,
    answers, writes, tshirt, and carry_only (pre-planning only: reuse the run's own, lineage or
    same-sizing prior found material and reply carried with found_path, else gap with cause
    no_prior_found_material; never halts). Without tshirt the sizing estimate applies. A UE run at M or
    above, or with unknown size, owes pre-planning and end-of-run; a known non-UE diff waives
    end-of-run. The gate resolves declared providers for mandatory slots and halts
    declaration_missing when none resolves. Other halt causes include agent_missing, agent_failed
    (unreadable report), output_missing, and output_malformed. Pre-planning reads each provider's
    research-found-material.json and, for building runs when owed by the declaration,
    corpus-basis.md. A json-only declaration waives the provider's basis and permits empty
    decisions. The gate derives insufficiency from the reported fields. End-of-run reads each
    provider's report. Alignment FINDING and MISS rows ride an ok reply for the fixer, with a
    halting flag where applicable.

    Returns {verdict, cause, plugin, decision_ids, low_confidence_ids, gap_ids, commissions,
    thin, findings, carried, skipped}, plus optional message, slot, written, answered_ids,
    answers_dir, or headers_skipped. Verdict is ok, research_leg, research_belt, or refused.
    Refusals add ok: false and error. Pre-planning writes the merged run-level files on ok.
    """
    reply = _gate(params, repo_root)
    run_id = params.get("run_id") if isinstance(params, dict) else None
    if (
        reply.get("verdict") == ac.HALT_RESEARCH_BELT and isinstance(run_id, str)
        and run_id.startswith(RUN_ID_PREFIX) and safe_id(run_id)
    ):
        root = Path(repo_root) if repo_root else Path.cwd()
        try:
            root = main_worktree_root(root)
        except ValueError:
            pass
        mark_halted(root, run_id, str(reply.get("cause") or ac.HALT_RESEARCH_BELT))
    return reply


def _gate(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Verdict for the research-belt `slot` of run `run_id`.

    Params: ``run_id``, ``slot`` (`pre-planning` or `end-of-run`), ``providers`` (the resolver's provider
    rows), ``sizing`` (the run's sizing path; owed by pre-planning; a found file naming a sizing this run or a run it continues was bound to is re-keyed to it before the check, any other sizing still halts), optional ``research`` (true: the run
    has no building step, so `corpus-basis.md` is not owed, and a knowledge gap is carried forward as ``commissions`` on an ok
    reply whatever their sources), optional ``answers`` (true: read each commission's answer under
    `pre-planning/research-leg/`; all valid publishes with a `## Research answers` section, else halts `knowledge_gap`
    naming the unanswered ids), optional ``writes`` (the run's repo-relative diff paths; with no UE surface among them the end-of-run slot is not owed), optional ``tshirt`` (the run's size at fire
    time; absent, `estimate.tshirt` of ``sizing`` is read, and an unknown size in a UE repo counts as M or above).
    Optional ``publish_staged`` (true, pre-planning only): ignore the providers and sizing, publish the run-level `corpus-basis.md` from the staged
    provider bases via `ensure_run_basis` and reply ``ok`` with ``published`` (the repo-relative path, or null when nothing was published); never halts.
    In a UE repo a run at M or above owes both slots: no provider halts `declaration_missing`. An end-of-run FINDING or MISS never halts. The root is the `repo_root` argument, never a param. Returns ``{verdict:
    ok|research_leg|research_belt|refused, cause, plugin, decision_ids, low_confidence_ids, gap_ids, commissions, thin,
    findings, carried, skipped, message?, written?, answered_ids?, answers_dir?}``; ``skipped`` rows (`{plugin, cause: rag_degraded, message}`)
    name a provider whose found file carries `rag_degraded` (or, for a basis-owing provider, is empty) and whose owed basis is absent or invalid, or a json-only provider declaring `rag_degraded`: it is waived, a thin
    `example-retrieval-repo index` row stands in (also written to the merged found file), and the reply stays ``ok``; a building run's gap replies ``research_leg`` with the
    commissions to answer, a grounding commission synthesized for each low decision none names, except a commission that
    names a reachable source (URL, existing path, corpus band, engine-source path) or cites one of the run's context paths or
    revise-note sources: it is ``carried`` (`{id, sources, via}`, also written to the basis as `## Commission sources`), and a
    run whose every gap is carried replies ``ok`` as a building run; a ``refused`` reply also carries ``ok: false`` and ``error``: ``cause`` is one of `ask_contract.BELT_CAUSES` on a halt; ``thin``
    rows are routed flags and never halt, except that in a UE repo thin rows from, or a `knowledge_gap` halt over, the ue-addon provider's found doc halt `ue_bands_unsearched` unless it carries a valid `ue_bands_searched` block (a URL commission source never carries a gap there); end-of-run ``findings`` ride the ok reply for the fixer route and never halt (each finding row carries `class` (`belt_self` for a line about the research material: a missing sha pin, a non-bearing cite, a probe not run; else `diff`) and `halting`, true only for a diff-class MISS or unsourced-claim FINDING when ``writes`` is absent or touches a UE surface; header lines are not read and are counted in `headers_skipped`). A malformed report halts `output_malformed`; a mandatory report that is absent or unreadable halts `output_missing` or `agent_failed`, respectively. Writes
    only the pre-planning run-level files, and only on ok.

    A provider with no found file yields a ``skipped`` row (`{plugin, cause: found_missing, message}`) and a thin row; nothing is written
    into its directory. Open commissions over a thin corpus (a `rag_degraded` or `found_missing` provider, or no findings at all), unanswered
    or with missing answers, become thin rows plus a ``skipped`` row (`cause: commission_unanswered`) and reply ``ok``; a healthy corpus
    still replies ``research_leg``.

    Optional ``plan_text`` (str; the staged plan's text): a commission marked not_needed by `dispatch.research_belt_commission_mark`
    is dropped from the halt, with a `commission_not_needed` ``skipped`` row and a ``not_needed`` list (`{id, reason}`) on the reply,
    unless the plan text names its qualified id or `decision_id`; with no plan text the mark stands.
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
    if slot == SLOT_PRE_PLANNING and params.get("publish_staged") is True:
        return _reply(VERDICT_OK, published=ensure_run_basis(root / record_homes.home_rel("warp") / run_id, root))
    if not isinstance(providers, list) or not all(isinstance(p, dict) for p in providers):
        return _refused("providers must be a list of provider rows")
    for p in providers:
        if not (isinstance(p.get("plugin"), str) and safe_id(p["plugin"])):
            return _refused(f"plugin {p.get('plugin')!r} is not one safe path segment")
    plan_text = params.get("plan_text")
    if plan_text is not None and not isinstance(plan_text, str):
        return _refused("plan_text must be a string")
    sizing = _rel(params.get("sizing"), root)
    size = params.get("tshirt") if isinstance(params.get("tshirt"), str) and params["tshirt"].strip() else _sizing_tshirt(sizing, root)
    writes = [] if params.get("research") is True else _write_list(params.get("writes"))
    mandatory = _mandatory.mandatory_slots(root, size, writes)
    if slot in mandatory:
        providers = _belts.resolve(slot, root, writes=[])["providers"]
    rows = sorted(providers, key=lambda p: p["plugin"])
    if slot == SLOT_PRE_PLANNING and rows and not sizing:
        return _refused("sizing is required for pre-planning")
    absent = [p["plugin"] for p in rows if p.get("missing")]
    if absent:
        names = ", ".join(absent)
        return _halt(ac.BELT_CAUSE_AGENT_MISSING, names, f"the selected agent is not installed for: {names}")
    if not rows:
        miss = _mandatory_miss(slot, rows, mandatory)
        if miss is not None:
            return miss
    run_dir = root / record_homes.home_rel("warp") / run_id
    if slot == SLOT_PRE_PLANNING and params.get("carry_only") is True:
        return _carry_only(run_dir, rows, sizing, root)
    if slot == SLOT_PRE_PLANNING:
        if not rows:
            return _reply(VERDICT_OK)
        return _pre_planning(
            run_dir, rows, sizing, bool(params.get("research")), root, bool(params.get("answers")), plan_text)
    return _end_of_run(
        run_dir, rows, root, writes, mandatory=slot in mandatory,
    ) if rows else _reply(VERDICT_OK)


def _write_list(value: Any) -> list[str]:
    return [w for w in value if isinstance(w, str)] if isinstance(value, list) else []


def _refused(message: str) -> dict:
    return _reply("refused", ok=False, error=message, message=message)
