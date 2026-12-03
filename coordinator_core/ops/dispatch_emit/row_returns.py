"""Row returns: the replies of finished rows another row waits on, persisted beside ``kept.json``.

Invariant: ``returns.json`` lives in the run record dir and is committed with it, so a resume on any
box reads the figures from the record, never from the box-local dispatch report. Stdlib only;
spawns no process.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Collection, Iterable
from pathlib import Path
from typing import Mapping, Optional

from coordinator_core.git import call_io_scope
from coordinator_core.ops.dispatch_emit import bg_isolation
from coordinator_core.session.declared_writes import declare_write

RETURNS_FILE = "returns.json"
CONSUMED_RETURNS_PARAM = "consumed_returns"

# Bounds the committed record per consumed row while holding a verify-only row's figures whole.
RETURN_CAP_CHARS = 32000


def digest(text: str) -> str:
    """sha256 hex of ``text`` encoded UTF-8: the fingerprint ``kept.json`` records for a return."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_done(text: object) -> bool:
    """True when a reply's first line opens with ``DONE``."""
    return isinstance(text, str) and text.lstrip().upper().startswith("DONE")


def _capped(text: str, report_path: Optional[str], sole_copy: bool = False) -> str:
    if len(text) <= RETURN_CAP_CHARS:
        return text
    where = "no other copy exists" if sole_copy else f"full reply in box-local report {report_path or 'unrecorded'}"
    return text[:RETURN_CAP_CHARS] + f"\n[reply cut at {RETURN_CAP_CHARS} chars; {where}]"


def write(
    record_dir: Path,
    returns: Mapping[str, str],
    report_paths: Optional[Mapping[str, str]] = None,
    sole_copy: Collection[str] = (),
) -> Optional[Path]:
    """Write ``returns.json`` (``{row: {"text", "sha256"}}``, UTF-8, LF, sorted keys); None and no file when empty.

    A row in ``sole_copy`` (an in-band row with no report file) names no box-local report in its cut notice.
    """
    entries = {}
    for row, text in returns.items():
        if isinstance(row, str) and isinstance(text, str):
            cut = _capped(text, (report_paths or {}).get(row), row in sole_copy)
            entries[row] = {"text": cut, "sha256": digest(cut)}
    if not entries:
        return None
    path = Path(record_dir) / RETURNS_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(entries, sort_keys=True, indent=2) + "\n")
    except OSError:
        return None
    declare_write(path)
    return path


def read(record_dir: Path, *, bounded: bool = False) -> dict[str, dict]:
    """``{row: {"text", "sha256"}}``; absent, malformed or sha-mismatched entries dropped (``{}``).

    Never raises unless ``bounded``: then ``IoIndeterminate`` propagates when the read stalls past
    the bound (unknown state is not absence); only ``dispatch.ask_stage`` converts it to a reply.
    """
    try:
        raw = call_io_scope.read_bytes(Path(record_dir) / RETURNS_FILE, bounded=bounded)
        data = {} if raw is None else json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict] = {}
    for row, entry in data.items():
        if not isinstance(entry, dict):
            continue
        text, sha = entry.get("text"), entry.get("sha256")
        if isinstance(text, str) and isinstance(sha, str) and digest(text) == sha:
            out[row] = {"text": text, "sha256": sha}
    return out


def persisted_path(record_dir_rel: str) -> str:
    """Repo-relative POSIX path to ``returns.json`` under the record dir."""
    return f"{str(record_dir_rel).replace(chr(92), '/').rstrip('/')}/{RETURNS_FILE}"


#: Machine-local artifact holding the complete original worker replies; never a commit candidate.
WORKER_REPLIES_FILE = "worker-replies.json"
#: Bound for a digest-side quote of an original reply; the receipt keeps the complete text.
WORKER_QUOTE_CAP_CHARS = 1200


def quote(text: str, cap: int = WORKER_QUOTE_CAP_CHARS) -> str:
    """Bounded quote of an original worker reply, marking truncation; the receipt keeps the whole text."""
    if len(text) <= cap:
        return text
    return text[:cap] + f" [worker reply quoted to {cap} chars; truncated; complete text in the receipt]"


def worker_reply_receipt(originals: object) -> dict[str, dict]:
    """``{row: {"attempt", "text", "sha256", "status", "reask", "quote"}}`` from a run result's
    ``worker_replies`` map; malformed rows and a gap map read as ``{}``.

    Each entry digests the complete original text of the row's accepted work attempt; ``quote`` is
    the bounded form a digest reads.
    """
    if not isinstance(originals, dict):
        return {}
    out: dict[str, dict] = {}
    for row, o in originals.items():
        if not isinstance(row, str) or not row or not isinstance(o, dict) or not isinstance(o.get("text"), str):
            continue
        out[row] = {
            "attempt": o.get("attempt"),
            "text": o["text"],
            "sha256": digest(o["text"]),
            "status": o.get("status"),
            "reask": o.get("reask") is True,
            "quote": quote(o["text"]),
        }
    return out


def write_worker_replies(record_dir: Path, originals: object) -> Optional[Path]:
    """Atomically write the attempt receipt (``worker-replies.json``: complete originals plus their
    digests, UTF-8, LF, sorted keys); tmp-then-replace per writer so simultaneous rows never
    observe a torn file. None and no file when nothing eligible. The artifact is machine-local run
    data: it is never declared as a run write, so it stays outside commit candidates and payloads.

    Speculative until an engine caller names it: no production code calls this yet — the run
    result's ``worker_replies`` field is the current delivery route — so the beside-the-record
    artifact R1 asks for exists only as this seam plus its tests.
    """
    entries = worker_reply_receipt(originals)
    if not entries:
        return None
    path = Path(record_dir) / WORKER_REPLIES_FILE
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(entries, sort_keys=True, indent=2) + "\n")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return None
    return path


def read_worker_replies(record_dir: Path) -> dict[str, dict]:
    """``{row: receipt}`` from ``worker-replies.json``; absent, malformed or sha-mismatched entries dropped (``{}``)."""
    try:
        raw = (Path(record_dir) / WORKER_REPLIES_FILE).read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict] = {}
    for row, o in data.items():
        if not isinstance(row, str) or not isinstance(o, dict):
            continue
        text, sha = o.get("text"), o.get("sha256")
        if isinstance(text, str) and isinstance(sha, str) and digest(text) == sha:
            out[row] = o
    return out


_STATUS_RE = re.compile(r"^(DONE|PARTIAL|BLOCKED|CHECKPOINT)\b", re.IGNORECASE | re.MULTILINE)
_TOKEN_RE = re.compile(r"^" + bg_isolation.INBAND_TOKEN + r":", re.MULTILINE)


def _inband_parts(params: object) -> dict[str, tuple[str, str]]:
    """``{row: (status head, in-band text)}`` over ``params[CONSUMED_RETURNS_PARAM]``; ``{}`` when it is not a dict.

    A reply that is DONE and quotes the refusal without a token is whole: head the reply, text empty.
    """
    consumed = params.get(CONSUMED_RETURNS_PARAM) if isinstance(params, dict) else None
    if not isinstance(consumed, dict):
        return {}
    out: dict[str, tuple[str, str]] = {}
    for row, reply in consumed.items():
        body = bg_isolation.inband_text(reply)
        if not isinstance(row, str) or body is None:
            continue
        status = _STATUS_RE.search(reply)
        token = _TOKEN_RE.search(reply, status.end()) if status else None
        out[row] = (reply[: token.start()], body) if token else (reply, "")
    return out


def _head_done(head: str) -> bool:
    status = _STATUS_RE.search(head)
    return status is not None and status.group(1).upper() == "DONE"


def inband_reports(params: object) -> dict[str, str]:
    """``{row: text}`` of each consumed reply that carries its report in-band; ``{}`` for malformed input.

    The text is the reply's status head plus the in-band report when the head reads DONE, else the head
    alone: a status line the report merely quotes never reads as the row's own.
    """
    return {row: head + body if _head_done(head) else head for row, (head, body) in _inband_parts(params).items()}


def inband_done(params: object) -> frozenset[str]:
    """Rows whose in-band reply's status head reads DONE."""
    return frozenset(row for row, (head, _body) in _inband_parts(params).items() if _head_done(head))


def inband_done_chunks(root: Path, chunks: Iterable, params: object, skip: Collection[str] = ()) -> list:
    """The ``chunks`` that are in-band DONE in ``params``, not in ``skip`` and have no report file under ``root``."""
    done = inband_done(params)
    return [
        c for c in chunks
        if c.id in done and c.id not in skip and not (c.report and (root / c.report).is_file())
    ]


def report_reader(
    read_rel: Callable[[str], Optional[str]], chunks: Iterable, inband: Mapping[str, str]
) -> Callable[[str], Optional[str]]:
    """``read_rel`` that answers the in-band text for a chunk's report path when the file is absent."""
    by_rel = {c.report: inband[c.id] for c in chunks if c.report and c.id in inband}
    if not by_rel:
        return read_rel

    def _read(rel: str) -> Optional[str]:
        text = read_rel(rel)
        return text if text is not None else by_rel.get(rel)

    return _read


def seed_report_cache(root: Path, chunks: Iterable, inband: Mapping[str, str], cache: dict) -> None:
    """Put each in-band row's text into ``cache`` under its report path when that report file is absent."""
    for c in chunks:
        text = inband.get(c.id)
        if text is not None and c.report and c.report not in cache and not (root / c.report).is_file():
            cache[c.report] = text


def persist_inband(root: Path, record_dir_rel: Optional[str], params: object, chunks: Iterable) -> Optional[str]:
    """Write the in-band replies into the record dir's ``returns.json`` beside any entries it holds.

    Returns the repo-relative path to append to the landing, or None when nothing in-band was consumed,
    the run has no record dir or the write failed.
    """
    rows = inband_reports(params)
    if not rows or not record_dir_rel:
        return None
    record_dir = root / record_dir_rel
    reports = {c.id: c.report for c in chunks if c.report}
    sole = {r for r in rows if r not in reports or not (root / reports[r]).is_file()}
    merged = {row: entry["text"] for row, entry in read(record_dir).items()}
    merged.update({row: params[CONSUMED_RETURNS_PARAM][row] for row in rows})
    return persisted_path(record_dir_rel) if write(record_dir, merged, sole_copy=sole) is not None else None
