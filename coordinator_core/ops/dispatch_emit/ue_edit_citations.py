"""UE code edits in one agent transcript that carry no example-retrieval-repo citation. Pure, one streamed pass, no spawn.

An edit is a file-tool call (or a Bash write-shaped command) on a UE path whose result was not an
error. It is cited when the agent's own output names the path on a line with a `[rag: ...]`
citation that the agent's own successful code-index calls back.
"""

from __future__ import annotations

import json
import posixpath
import re
from pathlib import Path
from typing import Any, Optional

from coordinator_core.ops.dispatch_emit import docs_check_citations, rag_use
from coordinator_core.rag_servers import SERVERS, TOOL_PREFIXES

NO_EXAMPLE_RETRIEVAL_REPO_CALL = "no_example_retrieval_repo_call"
EXAMPLE_RETRIEVAL_REPO_FAILED = "example_retrieval_repo_failed"
UNBACKED_CITATION = "unbacked_citation"
NO_CITATION = "no_citation"
TRANSCRIPT_UNREADABLE = "transcript_unreadable"

_RAW_RAG = re.compile("mcp__(?:" + "|".join(SERVERS) + ")__")
_FILE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_RAW_UE_HINTS = ("source/", "source\\\\", "control/plugin", "control\\\\plugin", ".cpp", ".h", ".uasset")
_RAW_ERR = re.compile(r'"is_error"\s*:\s*true')
_DRIVE = re.compile(r"^[A-Za-z]:/")
_TOKEN = re.compile(r"[^\s'\"(),;|&<>=]+")
_REDIRECT = re.compile(r""">>?\s*['"]?([^\s;&|<>()'"]+)""")
_TEE = re.compile(r"\btee\b([^|;&\n]*)")
_INPLACE = re.compile(r"\b(?:sed|perl)\b[^|;&\n]*?\s(?:-[A-Za-z]*i(?=[\s.'\"]|$)|--in-place)")
_PY_WRITE = re.compile(r"write_text\(|\.write\(|open\([^)]*['\"][wax]\+?b?['\"]")


def _root_forms(root: str | Path) -> list[str]:
    forms: list[str] = []
    for candidate in (str(root), str(Path(root).resolve())):
        form = candidate.replace("\\", "/").rstrip("/")
        if form and form not in forms:
            forms.append(form)
    return forms


def _rel(path: str, roots: list[str]) -> Optional[str]:
    """`path` repo-relative with forward slashes; None when it falls outside the root."""
    p = path.replace("\\", "/")
    absolute = p.startswith("/") or bool(_DRIVE.match(p))
    if absolute:
        for r in roots:
            drive = bool(_DRIVE.match(r))
            head, rp = (p[: len(r) + 1].lower(), (r + "/").lower()) if drive else (p[: len(r) + 1], r + "/")
            if head == rp:
                p = p[len(r) + 1 :]
                break
        else:
            return None
    p = posixpath.normpath(p)
    return None if p.startswith("../") or p in ("..", ".") else p


def _ue_rel(path: str, roots: list[str]) -> Optional[str]:
    rel = _rel(path, roots)
    return rel if rel is not None and rag_use.touches_ue_path([rel]) else None


def _bash_edit_paths(command: str, roots: list[str]) -> list[str]:
    """UE paths a write-shaped Bash command names: a redirect target, a `tee` file, a `sed -i`/`perl -i` file, or an inline-python write."""
    found: list[str] = []

    def take(token: str) -> None:
        rel = _ue_rel(token.strip("'\""), roots)
        if rel and rel not in found:
            found.append(rel)

    for m in _REDIRECT.finditer(command):
        take(m.group(1))
    for m in _TEE.finditer(command):
        for tok in m.group(1).split():
            if not tok.startswith("-"):
                take(tok)
    for m in _INPLACE.finditer(command):
        for tok in _TOKEN.findall(re.split(r"[|;&\n]", command[m.start() :], maxsplit=1)[0]):
            take(tok)
    if "python" in command and _PY_WRITE.search(command):
        for tok in _TOKEN.findall(command):
            take(tok)
    return found


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def _names_path(line: str, rel: str, root_prefixes: list[str], unique_base: bool) -> bool:
    """True when `line` names `rel`, or its basename when only one edited path has it."""
    for prefix in root_prefixes:
        line = line.replace(prefix + "/", "")
    pats = [re.escape(rel)]
    if unique_base:
        pats.append(re.escape(posixpath.basename(rel)))
    return any(re.search(r"(?<![\w.\-/])" + p + r"(?![\w])", line) for p in pats)


def uncited_edits(transcript: Path, root: str | Path) -> list[dict]:
    """`[{path, reason}]` for each UE path the agent of `transcript` edited without a backed example-retrieval-repo citation.

    Reasons: `no_example_retrieval_repo_call`, `example_retrieval_repo_failed` (every call failed), `unbacked_citation`,
    `no_citation`. A transcript that cannot be read is `[{path: "", reason: "transcript_unreadable"}]`.
    """
    roots = _root_forms(root)
    edits: dict[str, str] = {}
    rag_calls: dict[str, tuple[str, str]] = {}
    errored: set[str] = set()
    texts: list[str] = []
    seq = 0
    try:
        with open(transcript, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                relevant = ("[rag:" in raw or ("mcp__" in raw and _RAW_RAG.search(raw) is not None)
                            or ('"is_error"' in raw and _RAW_ERR.search(raw) is not None))
                if not relevant and '"tool_use"' in raw:
                    low = raw.lower()
                    relevant = any(h in low for h in _RAW_UE_HINTS)
                if not relevant:
                    continue
                try:
                    obj = json.loads(raw)
                except ValueError:
                    continue
                msg = obj.get("message") if isinstance(obj, dict) else None
                content = msg.get("content") if isinstance(msg, dict) else None
                if not isinstance(content, list):
                    continue
                assistant = msg.get("role") == "assistant"
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    kind = block.get("type")
                    if kind == "tool_result":
                        if block.get("is_error"):
                            errored.add(str(block.get("tool_use_id")))
                        continue
                    if not assistant:
                        continue
                    if kind == "text":
                        texts.append(str(block.get("text") or ""))
                        continue
                    if kind != "tool_use":
                        continue
                    name = str(block.get("name") or "")
                    inp = block.get("input")
                    inp = inp if isinstance(inp, dict) else {}
                    seq += 1
                    uid = str(block.get("id") or f"anon-{seq}")
                    if name.startswith(TOOL_PREFIXES):
                        rag_calls[uid] = (name, json.dumps(inp, ensure_ascii=False))
                    elif name.endswith("StructuredOutput"):
                        texts.extend(_strings(inp))
                    elif name in _FILE_TOOLS:
                        fp = str(inp.get("file_path") or inp.get("notebook_path") or "")
                        rel = _ue_rel(fp, roots) if fp else None
                        if rel:
                            edits.setdefault(uid, rel)
                        elif fp and name == "Write" and not rag_use.touches_ue_path([fp]):
                            texts.append(str(inp.get("content") or ""))
                    elif name == "Bash" and isinstance(inp.get("command"), str):
                        for rel in _bash_edit_paths(inp["command"], roots):
                            edits.setdefault(f"{uid}:{rel}", rel)
    except OSError:
        return [{"path": "", "reason": TRANSCRIPT_UNREADABLE}]

    paths = sorted({rel for uid, rel in edits.items() if uid.split(":", 1)[0] not in errored})
    if not paths:
        return []
    good_calls = [c for uid, c in rag_calls.items() if uid not in errored]
    cite_lines: list[tuple[str, list[docs_check_citations.Citation]]] = []
    for text in texts:
        for line in text.replace("\\", "/").splitlines():
            if "[rag:" not in line:
                continue
            cites = [c for c in docs_check_citations.parse(line) if c.form == "rag"]
            if cites:
                cite_lines.append((line, cites))
    bases = [posixpath.basename(p) for p in paths]
    out: list[dict] = []
    for rel in paths:
        if not rag_calls:
            reason = NO_EXAMPLE_RETRIEVAL_REPO_CALL
        elif not good_calls:
            reason = EXAMPLE_RETRIEVAL_REPO_FAILED
        else:
            unique_base = bases.count(posixpath.basename(rel)) == 1
            mine = [(ln, cs) for ln, cs in cite_lines if _names_path(ln, rel, roots, unique_base)]
            if any(len(docs_check_citations.unbacked(cs, good_calls)) < len(cs) for _, cs in mine):
                continue
            reason = UNBACKED_CITATION if mine else NO_CITATION
        out.append({"path": rel, "reason": reason})
    return out
