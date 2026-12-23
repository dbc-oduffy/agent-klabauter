"""Finds scratch paths cited in a record's text and words the advisory that names
the copy call. Reads only the text in hand and stats only the files it cites; no
subprocess, no corpus walk, never a refusal.
"""

from __future__ import annotations

import filecmp
import os
import posixpath
import re
from datetime import date
from pathlib import Path
from typing import NamedTuple, Optional

from coordinator_core import run_scratch
from coordinator_core.session.output_tree_layout import locate, write_rel
from coordinator_core.session.record_homes import home_rel

_EVIDENCE_REL = home_rel("run-evidence")

_ROOT_KEY_RE = re.compile(r"^<?paths\.scratch_root>?(?=[/\\])")
_PREFIX = r"(?:<paths\.scratch_root>[/\\]|paths\.scratch_root[/\\]|(?:\.[/\\]+)?scratch[/\\]|[A-Za-z]:[/\\]|~[/\\]|[/\\])"
_PREFIX_RE = re.compile(_PREFIX)
# A path starts only at a boundary; a JSON "\n", "\r" or "\t" counts as one.
_BARE_RE = re.compile(
    r"(?:(?<![\w./\\~$>}-])|(?<=(?<!\\)\\[nrt]))" + _PREFIX + r"""[^\s"'`|]*"""
)
_QUOTED_RES = (
    re.compile(r"`([^`\n]+)`"),
    re.compile(r'(?<!\\)"((?:[^"\\\n]|\\.)+)"'),
    re.compile(r'\\"((?:[^"\\\n]|\\(?!"))+)\\"'),
    re.compile(r"(?<!\w)'([^'\n]+)'(?!\w)"),
    re.compile(r"\]\(<([^>\n]+)>\)"),
    re.compile(r"\]\(([^)\n]+)\)"),
)
_DRIVE_RE = re.compile(r"^[A-Za-z]:/")
_LINE_SUFFIX_RE = re.compile(r"(?::\d+(?:[-:]\d+)?|#L\d+(?:-L?\d+)?)$")
_PLACEHOLDER_RE = re.compile(r"[<>*{}$]")
_FLAG_OR_PATH_RE = re.compile(r"\s(?:-|" + _PREFIX + r")|\.[A-Za-z0-9]{1,8}\s")
_FILE_END_RE = re.compile(r"(?:\.[A-Za-z0-9]{1,8}(?::\d+)?|[/\\])$")


class Citation(NamedTuple):
    raw: str
    path: Path
    exists: bool


def is_decision_record(rel: str) -> bool:
    """True for a repo-relative handoff, decision record or PM flag path."""
    norm = rel.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    homes = (home_rel("handoffs"), "docs/decisions", home_rel("apm-rulings"), home_rel("pm-flags"))
    return norm.startswith(tuple(f"{h}/" for h in homes))


def _slashed(text: str) -> str:
    return re.sub(r"\\+", "/", text)


def _norm(path: str) -> str:
    out = posixpath.normpath(_slashed(path))
    return "/" + out.lstrip("/") if out.startswith("//") else out


def _below(path: str, root: str) -> bool:
    """True when `path` is strictly under `root` (both normalized)."""
    if _DRIVE_RE.match(path):
        path, root = path.casefold(), root.casefold()
    return path.startswith(root.rstrip("/") + "/")


def _root_forms(root: str) -> set[str]:
    forms = {_norm(root)}
    if os.path.isabs(root):
        forms.add(_norm(os.path.realpath(root)))
    return forms


def _trim(token: str) -> str:
    token = token.split("](", 1)[0]
    # A JSON-escaped newline or tab ends a forward-slash path.
    if "/" in token:
        token = re.split(r"(?<!\\)\\[nrt]", token, maxsplit=1)[0]
    while True:
        before = token
        token = _LINE_SUFFIX_RE.sub("", token.rstrip(".,;:!?\\"))
        if token.endswith("]") and token.count("]") > token.count("["):
            token = token[:-1]
        if token.endswith(")") and token.count(")") > token.count("("):
            token = token[:-1]
        if token == before:
            return token


def _resolve(
    token: str, repo: str, repo_forms: set[str], scratch: Optional[str]
) -> Optional[str]:
    """The normalized absolute path `token` cites in scratch, else None."""
    key = _ROOT_KEY_RE.match(token)
    body = token[key.end():] if key else token
    if _PLACEHOLDER_RE.search(body):
        return None
    if key:
        if not scratch:
            return None
        root = _norm(scratch)
        path = _norm(f"{root}/{_slashed(body).lstrip('/')}")
        return path if _below(path, root) else None
    if token.startswith("~"):
        token = os.path.expanduser(token)
    flat = _slashed(token)
    if not (flat.startswith("/") or _DRIVE_RE.match(flat)):
        path = _norm(f"{repo}/{flat}")
        return path if _below(path, f"{repo}/scratch") else None
    path = _norm(token)
    if scratch and any(_below(path, r) for r in _root_forms(scratch)):
        return path
    if any(_below(path, f"{r}/scratch") for r in repo_forms):
        return path
    if "scratchpad" in path.split("/")[:-1]:
        return path
    return None


def _exists(path: str) -> bool:
    if os.name != "nt" and _DRIVE_RE.match(path):
        return False
    try:
        return os.path.exists(path)
    except (OSError, ValueError):
        return False


def _candidates(text: str, repo_root: Path) -> list[tuple[int, str]]:
    """(position, trimmed token) for every path-shaped string, in text order."""
    spans: list[tuple[int, int]] = []
    found: list[tuple[int, str]] = []
    for pattern in _QUOTED_RES:
        for m in pattern.finditer(text):
            inner = m.group(1)
            if not _PREFIX_RE.match(inner) or not any(c.isspace() for c in inner):
                continue
            token = _trim(inner.strip())
            whole = os.path.join(repo_root, os.path.expanduser(token))
            if not _exists(whole) and (
                _FLAG_OR_PATH_RE.search(inner) or not _FILE_END_RE.search(inner)
            ):
                continue
            spans.append(m.span(1))
            found.append((m.start(1), token))
    for m in _BARE_RE.finditer(text):
        start = m.start()
        if any(lo <= start < hi for lo, hi in spans):
            continue
        token = m.group(0)
        before = text[start - 1] if start else ""
        if token.startswith("//") and before == ":":
            continue
        if before == "<":
            token = token.split(">", 1)[0]
        if before == "*":
            token = token.rstrip("*")
        found.append((start, _trim(token)))
    return sorted(found)


def find_citations(text: str, repo_root: Path) -> list[Citation]:
    """Scratch paths cited in `text`, first-seen order, one per resolved path."""
    scratch = os.environ.get(run_scratch.SCRATCH_PIN_ENV) or run_scratch.configured(
        "paths.scratch_root"
    )
    repo = _norm(os.path.abspath(repo_root))
    repo_forms = _root_forms(os.path.abspath(repo_root))
    out: list[Citation] = []
    seen: set[str] = set()
    for _, token in _candidates(text, repo_root):
        path = _resolve(token, repo, repo_forms, scratch)
        if path is None:
            continue
        seen_key = path.casefold() if _DRIVE_RE.match(path) else path
        if seen_key in seen:
            continue
        seen.add(seen_key)
        out.append(Citation(token, Path(path), _exists(path)))
    return out


def _quote(text: str) -> str:
    return '"' + re.sub(r'([\\"$`])', r"\\\1", text) + '"'


def _same_content(left: str, right: str) -> bool:
    if os.path.isfile(left) and os.path.isfile(right):
        return filecmp.cmp(left, right, shallow=False)
    if os.path.isdir(left) and os.path.isdir(right):
        names = sorted(os.listdir(left))
        return names == sorted(os.listdir(right)) and all(
            _same_content(os.path.join(left, n), os.path.join(right, n)) for n in names
        )
    return False


def _destination(
    citation: Citation, home: str, repo_root: Path, taken: set[str]
) -> tuple[str, bool]:
    """(repo-relative destination, already-copied). Never an existing path that
    differs, nor one another cited source was given."""
    name = citation.path.name
    stem, ext = posixpath.splitext(name)
    index = 1
    while True:
        candidate = name if index == 1 else f"{stem}-{index}{ext}"
        index += 1
        if candidate.casefold() in taken:
            continue
        rel = f"{home}/{candidate}"
        target = os.path.join(repo_root, rel)
        if os.path.lexists(target):
            if not (citation.exists and _same_content(str(citation.path), target)):
                continue
            taken.add(candidate.casefold())
            return rel, True
        taken.add(candidate.casefold())
        return rel, False


def advisory(record: str, text: str, repo_root: Path) -> Optional[str]:
    """The advisory for `record`'s text, or None when nothing is cited or on any
    internal error. The printed calls run from the repo root."""
    try:
        citations = find_citations(text, repo_root)
        if not citations:
            return None
        stem = Path(record.replace("\\", "/")).stem
        topic = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip(".-") or "record"
        home = locate(str(repo_root), f"{_EVIDENCE_REL}/{topic}")
        if not os.path.isdir(os.path.join(repo_root, home)):
            home = write_rel(_EVIDENCE_REL, topic, today=date.today())
        lines = [f"{record} cites scratch files that are not tracked:"]
        taken: set[str] = set()
        for citation in citations:
            rel, copied = _destination(citation, home, repo_root, taken)
            if copied:
                lines.append(f"- {citation.raw}: the copy is already there at {rel}")
                continue
            source = citation.path.as_posix()
            # Repo-relative inside the repo: a PM flag stores this text in a tracked file.
            for root in _root_forms(os.path.abspath(repo_root)):
                if _below(source, root):
                    source = source[len(root.rstrip("/")) + 1:]
                    break
            is_dir = (
                os.path.isdir(citation.path) if citation.exists else citation.raw.endswith(("/", "\\"))
            )
            call = (
                f"mkdir -p {_quote(home)} && cp {'-R ' if is_dir else ''}"
                f"{_quote(source)} {_quote(rel)}"
            )
            note = "" if citation.exists else " (not on this machine; run it where the file is)"
            lines.append(f"- {citation.raw}: {call}{note}")
        lines.append(
            "Run the calls from the repo root, point the record at the copy and commit the "
            "copy with it. Split a text file, or gzip any file that is binary or over the "
            "state/ size limit."
        )
        return "\n".join(lines)
    except Exception:
        return None
