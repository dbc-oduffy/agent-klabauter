"""Resolve an emitted research-pipeline run and append revisions to its revisions file.

A pipeline run's stages read ``revisions_rel(run_id)`` at stage start when the emitted script
carries ``REVISIONS_MARKER``; ``workflow.revise`` appends here.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Optional

from coordinator_core.atomic_append import append_line
from coordinator_core.ops._path_guard import contained_path, safe_id
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT, RUN_ID_PREFIX
from coordinator_core.ops.dispatch_emit.research_requirement_map import DEFAULT_REVISION_KIND, REVISION_KINDS
from coordinator_core.session.declared_writes import declare_write

__all__ = [
    "REVISIONS_MARKER", "FINISHED_REL", "HALTED_REL", "emitted_pipeline_run", "run_name", "revisions_rel", "finished_rel",
    "halted_rel", "mark_halted", "newest_run_for_sizing", "pipeline_run_state", "reads_revisions", "append_revision", "asks_peer_relay", "executing_run",
    "stage_mailboxes", "mail_revision", "carry_halted_revisions", "carry_sources", "revision_entries","research_finished", "closed_research_run",
    "LEDGER_GATE_NAME",
]

#: The preamble sentence an emitted pipeline script carries when its stages read the revisions file.
REVISIONS_MARKER = "Read the run's revisions file before acting; its newest entries override earlier scope."

_ESCAPED_MARKER = REVISIONS_MARKER.replace("'", "\\'")

_SCRIPT_SUFFIX = ".workflow.mjs"
_EMITTED_SUFFIX = _SCRIPT_SUFFIX + ".emitted.json"


def emitted_pipeline_run(root: Path, run_id: str) -> Optional[Path]:
    """Script path of an emitted pipeline run under ``root``, or None (wrong prefix, unsafe id, no receipt)."""
    if not isinstance(run_id, str) or not run_id.startswith(RUN_ID_PREFIX) or not safe_id(run_id):
        return None
    base = Path(root) / RUN_DIR_ROOT
    receipt = contained_path(base / f"{run_id}{_EMITTED_SUFFIX}", [base])
    if receipt is None or not receipt.is_file():
        return None
    return base / f"{run_id}.workflow.mjs"


def run_name(pipeline: str, run_id: str) -> str:
    """The run's directory and script-stem name: ``run_id`` when already a ``pipeline-`` id, else prefixed by ``pipeline``.

    Trap: a ``pipeline-``-prefixed id of another pipeline (``pipeline-research-...``) stays verbatim; re-prefixing it
    names a directory ``workflow.revise`` never writes.
    """
    return run_id if run_id.startswith(RUN_ID_PREFIX) else f"{RUN_ID_PREFIX}{pipeline}-{run_id}"


def revisions_rel(run_id: str) -> str:
    """Repo-relative path of the run's revisions file."""
    return f"{RUN_DIR_ROOT}/{run_id}/revisions.md"


#: Terminal marker the last composed stage writes under the run dir; its presence means the run finished.
FINISHED_REL = "finished.md"


def finished_rel(run_id: str) -> str:
    """Repo-relative path of the run's terminal marker."""
    return f"{RUN_DIR_ROOT}/{run_id}/{FINISHED_REL}"


#: Marker a halting gate writes under the run dir; its presence (without ``finished.md``) means the run halted.
HALTED_REL = "halted.md"


def halted_rel(run_id: str) -> str:
    """Repo-relative path of the run's halt marker."""
    return f"{RUN_DIR_ROOT}/{run_id}/{HALTED_REL}"


def mark_halted(root: Path, run_id: str, cause: str) -> Path:
    """Write the run's halt marker carrying ``cause`` (utf-8); idempotent, an existing marker is kept. Returns its path."""
    path = Path(root) / halted_rel(run_id)
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{str(cause).strip()}\n", encoding="utf-8")
        declare_write(path)
    return path


#: Durable run-record files under ``state/warp/<run_id>/``; any one means the run was fired.
STATE_FIRED_FILES = ("fire-intake.json", "halted.json", "run-stage.json")


def state_run_dir(root: Path, run_id: str) -> Path:
    """The run's durable record dir ``state/warp/<run_id>`` (not checked for existence)."""
    from coordinator_core.session import record_homes

    return Path(record_homes.home_dir(str(Path(root)), "warp")) / run_id


def state_halted(root: Path, run_id: str) -> bool:
    """True when the run's durable record dir holds ``halted.json``; False for an unsafe id."""
    return safe_id(run_id) and (state_run_dir(root, run_id) / "halted.json").is_file()


def state_fired(root: Path, run_id: str) -> bool:
    """True when the run's durable record dir holds ``fire-intake.json``, ``halted.json`` or ``run-stage.json``; False for an unsafe id."""
    if not safe_id(run_id):
        return False
    rec = state_run_dir(root, run_id)
    return any((rec / name).is_file() for name in STATE_FIRED_FILES)


def pipeline_run_state(root: Path, run_id: str) -> str:
    """"unknown" (no receipt or bad id), "finished", "halted" (halt marker, no terminal marker) or "live".

    Trap: "live" means no marker yet, not running; a failed final stage never writes one. ``finished.md`` wins over ``halted.md``.
    A durable ``state/warp/<run_id>/halted.json`` counts as a halt marker even with no scratch run dir.
    """
    if emitted_pipeline_run(root, run_id) is None:
        return "unknown"
    if (Path(root) / finished_rel(run_id)).is_file():
        return "finished"
    if (Path(root) / halted_rel(run_id)).is_file() or state_halted(root, run_id):
        return "halted"
    return "live"


def reads_revisions(script: str) -> bool:
    """True when the emitted script text carries ``REVISIONS_MARKER``, verbatim or JS-single-quote escaped.

    Trap: a grind PREAMBLE is emitted through ``_js_string_literal``, which writes the marker's apostrophe as ``\\'``.
    """
    return REVISIONS_MARKER in script or _ESCAPED_MARKER in script


#: Scripts `executing_run` reads, newest first; a research run older than this many fires is not the live one.
EXECUTING_SCAN_CAP = 40

_RELAY_VERB = r"(?:relay|forward|notify|ping|tell)"
_PEER = r"(?:peers?|sessions?|teammates?|siblings?|claude-[\w-]*-\d+)"
_PEER_RELAY = re.compile(
    rf"send[\s_-]*message|\b{_RELAY_VERB}\b[^.\n]{{0,80}}?\b{_PEER}(?![\w-])", re.IGNORECASE
)


def asks_peer_relay(text: str) -> bool:
    """True when ``text`` asks a stage to SendMessage, relay to or notify a peer session.

    Lexical and lenient toward prose that merely mentions a peer: a relay verb must govern the peer
    within one clause.
    """
    return _PEER_RELAY.search(str(text)) is not None


_SIZING_KEY = r'(?<![\w$])"?sizing"?\s*:\s*'


def _sizing_binding(sizing_rel: str) -> "re.Pattern[str]":
    """The `sizing` param of an emitted script's `research.close`, quoted or bare-keyed (the delivered script compacts its keys)."""
    return re.compile(_SIZING_KEY + re.escape(json.dumps(sizing_rel)))


#: Every JSON string or null bound to a sizing key; a lookahead, so a key inside another value is still seen.
_SIZING_VALUES = re.compile(_SIZING_KEY + r'(?=("[^"\\]*+(?:\\.[^"\\]*+)*+"|null))', re.DOTALL)

#: Most scripts `_script_sizings` remembers, least recently used dropped first; 25 repos of `EXECUTING_SCAN_CAP` scripts.
_SCRIPT_SIZINGS_MAX = 25 * EXECUTING_SCAN_CAP
#: Trap: a script modified this recently can be rewritten without its stat changing on a coarse file clock (FAT: 2s).
_UNSETTLED_NS = 2_000_000_000
_SCRIPT_SIZINGS: OrderedDict[str, tuple[tuple[int, int, int, int], frozenset[str]]] = OrderedDict()
_SCRIPT_SIZINGS_LOCK = threading.Lock()


def _script_sizings(script: Path) -> frozenset[str]:
    """The JSON literals bound to a sizing key in ``script``: ``json.dumps(rel) in`` it answers as ``_sizing_binding(rel).search``.

    Reused while the file's mtime, size, ctime and inode are unchanged; dropped when one differs or past
    ``_SCRIPT_SIZINGS_MAX``. A just-modified script and a failed read are never retained. Raises what stat and
    read raise. Thread-safe.
    """
    key = os.path.abspath(script)
    stat = os.stat(key)
    signature = (stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns, stat.st_ino)
    with _SCRIPT_SIZINGS_LOCK:
        held = _SCRIPT_SIZINGS.get(key)
        if held is not None and held[0] == signature:
            _SCRIPT_SIZINGS.move_to_end(key)
            return held[1]
    settled = time.time_ns() - stat.st_mtime_ns > _UNSETTLED_NS
    sizings = frozenset(_SIZING_VALUES.findall(script.read_text(encoding="utf-8")))
    if settled:
        with _SCRIPT_SIZINGS_LOCK:
            _SCRIPT_SIZINGS[key] = (signature, sizings)
            _SCRIPT_SIZINGS.move_to_end(key)
            while len(_SCRIPT_SIZINGS) > _SCRIPT_SIZINGS_MAX:
                _SCRIPT_SIZINGS.popitem(last=False)
    return sizings


def newest_run_for_sizing(root: Path, sizing_rel: str) -> Optional[str]:
    """The newest research ``pipeline-`` run id whose emitted script closes against ``sizing_rel``, in any state, else None.

    The script carries its ``research.close`` params (``"sizing": <rel>``), so the run is found by that
    path alone; newest script wins. An unchanged script is not re-read (`_script_sizings`).
    """
    base = Path(root) / RUN_DIR_ROOT
    needle = json.dumps(sizing_rel)
    try:
        scripts = sorted(
            base.glob(f"{RUN_ID_PREFIX}research-*{_SCRIPT_SUFFIX}"), key=lambda p: p.stat().st_mtime, reverse=True
        )
    except OSError:
        return None
    for script in scripts[:EXECUTING_SCAN_CAP]:
        run_id = script.name[: -len(_SCRIPT_SUFFIX)]
        if pipeline_run_state(root, run_id) == "unknown":
            continue
        try:
            if needle in _script_sizings(script):
                return run_id
        except OSError:
            continue
    return None


#: Ledger-gate verdict a research pipeline writes under its run dir before it finishes.
LEDGER_GATE_NAME = "ledger-gate.json"


def research_finished(root: Path, run_id: str) -> bool:
    """True when the run is ``finished`` and its ``ledger-gate.json`` parses to a dict with ``ok is True``. Never raises."""
    try:
        if pipeline_run_state(root, run_id) != "finished":
            return False
        gate = json.loads((Path(root) / RUN_DIR_ROOT / run_id / LEDGER_GATE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(gate, dict) and gate.get("ok") is True


def closed_research_run(root: Path, sizing_rel: str) -> Optional[str]:
    """The newest research run for ``sizing_rel`` that is ``research_finished`` and has a trail record on disk, else None.

    Stats and reads only, no git spawn; an unsafe id skips that run. An unchanged script is not re-read
    (`_script_sizings`); finished, ledger-gate and trail state are read on every call. Never raises.
    """
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops._research_trail import locate_trail

    try:
        base = Path(root) / RUN_DIR_ROOT
        needle = json.dumps(sizing_rel)
        entries = wrd.listing(base)
        if entries is None:
            return None
        head = f"{RUN_ID_PREFIX}research-"
        scripts = sorted(
            (e for e in entries if e.name.startswith(head) and e.name.endswith(_SCRIPT_SUFFIX)), key=lambda e: e.mtime, reverse=True
        )
    except (OSError, TypeError, ValueError):
        return None
    for listed in scripts[:EXECUTING_SCAN_CAP]:
        script = base / listed.name
        run_id = listed.name[: -len(_SCRIPT_SUFFIX)]
        try:
            if needle not in _script_sizings(script) or not research_finished(root, run_id):
                continue
            if locate_trail(Path(root), run_id) is not None:
                return run_id
        except (OSError, ValueError):
            continue
    return None


def carry_sources(root: Path, sizing_rel: str) -> list[str]:
    """Research ``pipeline-`` run ids bound to ``sizing_rel`` whose revisions a re-emit carries, oldest first.

    A source is a bound run (its script's ``research.close`` names ``sizing_rel``; an unbound or
    ``pipeline-repo-*`` run never is) that is ``halted`` or held (``held.json`` present in its record dir,
    in any readable state). Trap: held is the file, never the marker state; a stale ``live`` run is no
    source unless held. Scans the newest ``EXECUTING_SCAN_CAP`` scripts.
    """
    from coordinator_core.ops.dispatch_emit import run_hold
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    base = Path(root) / RUN_DIR_ROOT
    needle = _sizing_binding(sizing_rel)
    try:
        scripts = sorted(
            ((p.stat().st_mtime, p) for p in base.glob(f"{RUN_ID_PREFIX}research-*{_SCRIPT_SUFFIX}")),
            key=lambda item: (item[0], item[1].name), reverse=True,
        )
    except OSError:
        return []
    found: list[str] = []
    for _mtime, script in scripts[:EXECUTING_SCAN_CAP]:
        run_id = script.name[: -len(_SCRIPT_SUFFIX)]
        state = pipeline_run_state(root, run_id)
        if state == "unknown":
            continue
        try:
            if not needle.search(script.read_text(encoding="utf-8")):
                continue
        except OSError:
            continue
        if state == "halted" or run_hold.read_hold_state(Path(root) / RECORD_DIR_ROOT / run_id).kind != run_hold.ABSENT:
            found.append(run_id)
    found.reverse()
    return found


def _revision_blocks(root: Path, run_id: str) -> list[tuple[tuple[str, str], str]]:
    """The run's revision blocks as `((original run, id), block text)`, file order; the identity is `revision_entries`'s.

    Blocks `revision_entries` drops (an empty body) are dropped here too.
    """
    try:
        text = (Path(root) / revisions_rel(run_id)).read_text(encoding="utf-8")
    except OSError:
        return []
    heads = list(REVISION_HEADING_RE.finditer(text))
    out: list[tuple[tuple[str, str], str]] = []
    for n, head in enumerate(heads, 1):
        end = heads[n].start() if n < len(heads) else len(text)
        if not text[head.end():end].strip():
            continue
        carried = _CARRIED_ID_RE.match(head.group(0))
        key = (carried.group(1), f"revision-{carried.group(2)}") if carried else (run_id, f"revision-{n}")
        out.append((key, text[head.start():end].strip("\n")))
    return out


def carry_halted_revisions(repo_root: str | None, sizing_rel: str, name: str) -> None:
    """Copy every `carry_sources` run's revisions into the new run's file, each heading prefixed `carried from <run_id>`.

    Blocks keep their original ids and runs, oldest source first, one per `(original run, id)` (never by text:
    the same text under two runs stays two blocks). Zero blocks write nothing.

    Trap: an existing target file is never overwritten, so a recompose does not re-carry. The file is
    assembled from every source and written once.
    """
    if not repo_root or not sizing_rel:
        return
    root = Path(repo_root)
    target = root / revisions_rel(name)
    if target.exists():
        return
    seen: set[tuple[str, str]] = set()
    blocks: list[str] = []
    for prior in carry_sources(root, sizing_rel):
        if prior == name:
            continue
        for key, block in _revision_blocks(root, prior):
            if key in seen:
                continue
            seen.add(key)
            blocks.append(re.sub(r"^## ", f"## carried from {prior}: ", block, count=1))
    if not blocks:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n\n".join(blocks) + "\n\n", encoding="utf-8")
    declare_write(target)


def executing_run(root: Path, sizing_rel: str) -> Optional[str]:
    """The live research ``pipeline-`` run id whose emitted script closes against ``sizing_rel``, else None.

    Trap: only the newest run of the sizing can be live; an older run a newer emitted script superseded is
    never returned, marker or not.
    """
    run_id = newest_run_for_sizing(root, sizing_rel)
    if run_id is not None and pipeline_run_state(root, run_id) == "live":
        return run_id
    return None


#: invariant: one match per revision block; a native block's ordinal is its id (`<run_id>:revision-<n>`), so a verbatim and its note, stamped the same second, stay two; a carried block keeps its original `revision-<n>` and halted run (`_CARRIED_ID_RE`).
REVISION_HEADING_RE = re.compile(r"(?m)^## (?:.+?: )?\S+ from .+ \(.+\)$")


def append_revision(
    root: Path, run_id: str, text: str, sender: str, kind: str, *, rel: Optional[str] = None,
    revision_kind: Optional[str] = None,
) -> Path:
    """Append one stamped block to the run's revisions file in a single write; returns the file path.

    ``rel`` overrides the repo-relative file (a blitz run's); default is ``revisions_rel(run_id)``.
    ``kind`` is the delivery form; ``revision_kind`` (one of ``REVISION_KINDS``, else ValueError) declares
    what the revision is and is stamped in the heading only when given.
    """
    if revision_kind is not None:
        if revision_kind not in REVISION_KINDS:
            raise ValueError(f"revision_kind {revision_kind!r} is not one of {', '.join(REVISION_KINDS)}")
        kind = f"{kind}; kind: {revision_kind}"
    path = Path(root) / (rel if rel is not None else revisions_rel(run_id))
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    body = re.sub(r"(?m)^## ", r"\\## ", str(text).strip("\n"))
    try:
        held = len(REVISION_HEADING_RE.findall(path.read_text(encoding="utf-8")))
    except OSError:
        held = 0
    block = f"## revision-{held + 1}: {stamp} from {sender} ({kind})\n\n{body}\n\n"
    append_line(path, block.encode("utf-8"))
    declare_write(path)
    return path


_REVISION_STAMP_RE = re.compile(r"(\d{4}-\d\d-\d\dT[\d:]+Z) from ")
_REVISION_KIND_RE = re.compile(r"; kind: ([a-z]+)\)$")
#: A carried heading `## carried from <run>: [carried from <run>: ...]revision-<n>: ...`: the innermost run and its `<n>`.
_CARRIED_ID_RE = re.compile(r"^## (?:carried from \S+: )*?carried from (\S+): revision-(\d+): ")


def revision_entries(root: Path, run_id: str) -> list[dict]:
    """The run's revisions file as `carried_notes`-shaped entries `{id: "revision-<n>", note, at, run, retracted: None, kind}`, file order.

    `kind` is the heading's declared revision kind, `DEFAULT_REVISION_KIND` when it declares none.

    A native block's `<n>` is its place in the file, the same ordinal `append_revision` names, and its `run` is
    `run_id`. A block carried by `carry_halted_revisions` keeps the original `<n>` and the halted run it came
    from (the innermost, when carried twice); a carried heading with no `revision-<n>` falls back to its place
    and `run_id`. A missing or unreadable file gives `[]`; an escaped `\\## ` in a body reads back as `## `.
    """
    try:
        text = (Path(root) / revisions_rel(run_id)).read_text(encoding="utf-8")
    except OSError:
        return []
    heads = list(REVISION_HEADING_RE.finditer(text))
    out: list[dict] = []
    for n, head in enumerate(heads, 1):
        end = heads[n].start() if n < len(heads) else len(text)
        body = re.sub(r"(?m)^\\## ", "## ", text[head.end():end]).strip()
        stamp = _REVISION_STAMP_RE.search(head.group(0))
        carried = _CARRIED_ID_RE.match(head.group(0))
        declared = _REVISION_KIND_RE.search(head.group(0))
        if body:
            out.append({
                "id": f"revision-{carried.group(2) if carried else n}", "note": body, "at": stamp.group(1) if stamp else "",
                "run": carried.group(1) if carried else run_id, "retracted": None,
                "kind": declared.group(1) if declared and declared.group(1) in REVISION_KINDS else DEFAULT_REVISION_KIND,
            })
    return out


#: The run's upward mailbox; a revision is never mailed to it.
_EM_MAILBOX = "_em.jsonl"


def stage_mailboxes(root: Path, run_id: str) -> Optional[list[Path]]:
    """Mailbox files of the stages dispatched so far (``<run dir>/mail/*.jsonl`` minus the EM's), sorted.

    None when the run has no ``mail`` directory: the stages cannot be enumerated from run state.
    """
    mail = Path(root) / RUN_DIR_ROOT / run_id / "mail"
    try:
        return sorted(p for p in mail.glob("*.jsonl") if p.name != _EM_MAILBOX and p.is_file())
    except OSError:
        return None


def mail_revision(root: Path, run_id: str, text: str, sender: str, kind: str) -> tuple[list[str], list[str]]:
    """Append the revision as one ``{"from","text"}`` line to every dispatched stage's mailbox.

    Returns ``(delivered, unreached)`` stage names; ``unreached`` holds each mailbox the write failed on,
    or the single entry ``"<stages not enumerable: no mail directory>"`` when the run has none.
    """
    boxes = stage_mailboxes(root, run_id)
    if not (Path(root) / RUN_DIR_ROOT / run_id / "mail").is_dir() or boxes is None:
        return [], ["<stages not enumerable: no mail directory>"]
    line = json.dumps({"from": sender, "text": f"REVISION ({kind}): {text}"}, ensure_ascii=False) + "\n"
    delivered: list[str] = []
    unreached: list[str] = []
    for box in boxes:
        try:
            append_line(box, line.encode("utf-8"))
            declare_write(box)
            delivered.append(box.stem)
        except OSError:
            unreached.append(box.stem)
    return delivered, unreached
