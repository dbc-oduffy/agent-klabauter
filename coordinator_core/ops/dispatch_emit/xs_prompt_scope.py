"""Which staged prompt bodies an XS run can read, judged from the script the run executes.

Every doubt keeps the body: an over-kept body costs bytes, a dropped one breaks the run.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Optional

from coordinator_core.ops.dispatch_emit import ask_staged_prompts as _asp
from coordinator_core.ops.dispatch_emit.script_rename import _split

#: invariant: whole-line markers around script text an XS run cannot reach.
XS_UNREACHABLE_OPEN = "// xs-unreachable:open"
XS_UNREACHABLE_CLOSE = "// xs-unreachable:close"

_DECL = re.compile(r"(?<![\w$.])(?:const|let|var)\s+(_[\w$]*)\s*=(?![=>])")
_NEXT_DECLARATOR = re.compile(r"\s*(_[\w$]*)\s*=(?![=>])")
_IDENT = re.compile(r"(?<![\w$])_[\w$]*")
_FUNCTION_INIT = re.compile(r"\s*(?:async\b\s*)?(?:function\b|\([^()]*\)\s*=>|[\w$]+\s*=>)")
_READER_INIT = re.compile(r"\s*\(?\s*([\w$]+)\s*\)?\s*=>[^()]*?\+\s*\1\s*\+")
_CALL = re.compile(r"([\w$]+)?\s*\(")
_THROWER = re.compile(
    r"(?<![\w$.])const\s+([\w$]+)\s*=\s*async\s*\(?\s*[\w$]+\s*\)?\s*=>\s*\{\s*throw\s+new\s+Error\("
)
_STAND_IN = re.compile(
    r"(?<![\w$.])const\s+([\w$]+)\s*=\s*\(\s*[\w$]+\s*,\s*([\w$]+)\s*\)\s*=>\s*\{?\s*([\w$]+)\((?=[^;]*?\2\.label)"
)
_STRING = r"'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\""
_OPERAND = rf"(?:{_STRING}|(?<![\w$.])_[\w$]*)"
_CHAIN = re.compile(rf"{_OPERAND}(?:\s*\+\s*{_OPERAND})+")
_OPERAND_RE = re.compile(_OPERAND)
_INTERPOLATION = re.compile(r"\$\{\s*(_[\w$]*)\s*\}")
_ASSIGNS = re.compile(r"(?<![=!<>])=(?![=>])|\+\+|--")
_OPENERS, _CLOSERS = "([{", ")]}"


def _drop_regions(script: str) -> str:
    """trap: an unpaired, nested or stray marker returns ``script`` whole, never half-removed text."""
    out: list[str] = []
    open_at = False
    for line in script.splitlines(keepends=True):
        mark = line.strip()
        if mark == XS_UNREACHABLE_OPEN:
            if open_at:
                return script
            open_at = True
        elif mark == XS_UNREACHABLE_CLOSE:
            if not open_at:
                return script
            open_at = False
        elif not open_at:
            out.append(line)
    return script if open_at else "".join(out)


def _closing_paren(code: str, start: int) -> int:
    """Index of the bracket closing the one opened just before ``start``; -1 when unmatched."""
    depth = 0
    for i in range(start, len(code)):
        c = code[i]
        if c in _OPENERS:
            depth += 1
        elif c in _CLOSERS:
            if depth == 0:
                return i
            depth -= 1
    return -1


def _refused_names(script: str) -> set[str]:
    """Names, composed or delivered, of the stand-in that refuses an `agent(` call and ignores its prompt."""
    throwers = set(_THROWER.findall(script))
    return {"_xsNoAgent"} | {m.group(1) for m in _STAND_IN.finditer(script) if m.group(3) in throwers}


def _drop_refused_prompts(script: str) -> str:
    code = _split(script)[0]
    names = "|".join(re.escape(n) for n in _refused_names(script))
    out: list[str] = []
    last = 0
    for m in re.finditer(rf"(?<![\w$.])(?:{names})\(", code):
        if m.end() < last:
            continue
        end = _closing_paren(code, m.end())
        if end < 0:
            continue
        out.append(script[last : m.end()])
        last = end
    out.append(script[last:])
    return "".join(out)


def _init_end(code: str, start: int) -> int:
    """Index where the initializer starting at ``start`` ends: `;`, `,`, an unmatched closer or a finished line."""
    depth = 0
    for i in range(start, len(code)):
        c = code[i]
        if c in _OPENERS:
            depth += 1
        elif c in _CLOSERS:
            if depth == 0:
                return i
            depth -= 1
        elif depth == 0 and c in ";,":
            return i
        elif depth == 0 and c == "\n":
            before = code[start:i].rstrip()
            after = code[i:].lstrip()[:1]
            if before and before[-1] not in "+=?:&|>" and (not after or after not in "+?:.&|"):
                return i
    return len(code)


def _is_inert(init: str, readers: set[str]) -> bool:
    """True when evaluating ``init`` (a code view) does nothing: a function, or an expression whose only calls are reads."""
    if _FUNCTION_INIT.match(init):
        return True
    if re.search(r"(?<![\w$])(?:await|new)(?![\w$])", init):
        return False
    for m in _CALL.finditer(init):
        callee = m.group(1)
        if callee is not None and callee not in readers:
            return False
        if callee is None and init[: m.start()].rstrip().endswith((")", "]")):
            return False
    return True


def _call_spans(init: str) -> Optional[list[tuple[int, int]]]:
    """The outermost calls of ``init`` (a code view), or None when a literal outside them could reach more than its value.

    A literal outside every call argument reaches other code only through the const it initializes, so the calls
    alone stay live. A declaration, an assignment, a block or function, or a call on anything but a plain name gives None.
    """
    if _DECL.search(init):
        return None
    spans: list[tuple[int, int]] = []
    outside: list[str] = []
    last = 0
    for m in _CALL.finditer(init):
        if m.start() < last:
            continue
        before = init[: m.start()].rstrip()
        if m.group(1) is None:
            if before.endswith((")", "]", "`", "?.")):
                return None
            continue
        if before.endswith(".") and not re.search(r"[\w$]\??\.$", before):
            return None
        end = _closing_paren(init, m.end())
        if end < 0:
            return None
        spans.append((m.start(), end + 1))
        outside.append(init[last : m.start()])
        last = end + 1
    outside.append(init[last:])
    rest = " ".join(outside)
    return None if _ASSIGNS.search(rest) or re.search(r"[{`]|=>", rest) else spans


def _live_text(script: str) -> str:
    """``script`` without the initializers of `_` consts that no remaining code uses (their calls stay), plus folded concatenations."""
    code = _split(script)[0]
    readers = {"_readStagedPrompt"} | {
        m.group(1) for m in _DECL.finditer(code) if _READER_INIT.match(script[m.end() : _init_end(code, m.end())])
    }
    deferred: dict[str, list[list[tuple[int, int]]]] = {}  # name -> the kept spans of each of its initializers
    whole: dict[str, str] = {}

    def scan(start: int, stop: int) -> list[tuple[int, int]]:
        """The spans of ``code[start:stop]`` that run or are read whatever uses the consts declared there."""
        kept: list[tuple[int, int]] = []
        last = start
        for m in _DECL.finditer(code, start, stop):
            if m.start() < last:
                continue
            name, head, at = m.group(1), m.start(), m.end()
            while True:
                end = min(_init_end(code, at), stop)
                inert = _is_inert(code[at:end], readers)
                calls = [] if inert else _call_spans(code[at:end])
                if calls is None:
                    break  # it stays live; the declarations inside it are judged on their own
                deferred.setdefault(name, []).append(scan(at, end) if inert else [(at, end)])
                whole[name] = script[at:end].strip()
                kept += [(last, head), *((at + a, at + b) for a, b in calls)]
                last = end
                more = _NEXT_DECLARATOR.match(code, end + 1) if code[end : end + 1] == "," else None
                if more is None:
                    break
                name, head, at = more.group(1), end + 1, more.end()
        return [*kept, (last, stop)]

    queue = scan(0, len(code))
    live: list[str] = []
    used: set[str] = set()
    while queue:
        a, b = queue.pop(0)
        live.append(script[a:b])
        for name in _IDENT.findall(code, a, b):
            if name not in used:
                used.add(name)
                queue += [span for spans in deferred.get(name, ()) for span in spans]
    text = "\n".join(live)
    return text + "\n" + _folded(text, whole)


def _folded(text: str, inits: Mapping[str, str]) -> str:
    """The concatenations in ``text`` with string consts substituted, so a name split across consts is still seen."""
    memo: dict[str, str] = {}

    def value(token: str) -> str:
        if token[0] in "'\"":
            return token[1:-1]
        if token not in memo:
            memo[token] = "\x00"
            init = inits.get(token, "")
            if _OPERAND_RE.fullmatch(init) or _CHAIN.fullmatch(init):
                memo[token] = "".join(value(t) for t in _OPERAND_RE.findall(init))
        return memo[token]

    chains = ["'" + "".join(value(t) for t in _OPERAND_RE.findall(m.group(0))) + "'" for m in _CHAIN.finditer(text)]
    holes = _INTERPOLATION.sub(lambda m: value(m.group(1)), text)
    return "\n".join(chains) + ("\n" + holes if holes != text else "")


def _reference_name(name: str) -> str:
    """The spelling a reference to the sink or manifest name ``name`` must hold: a phase child's file name, else ``name``."""
    if _asp.is_child_key(name) or name.startswith("phases/"):
        return name.rsplit("/", 1)[-1]
    return name


def _names_in(text: str, names: Collection[str]) -> set[str]:
    found: set[str] = set()
    for name in names:
        ref = _reference_name(name)
        if ref not in text:
            continue
        esc = re.escape(ref)
        if re.search(rf"(?<=['\"`/]){esc}(?=['\"`\\])|(?<![\w~-]){esc}\.md(?!\w)", text):
            found.add(name)
    return found


def reachable_names(script: str, sink_names: Collection[str]) -> frozenset[str]:
    """The names of ``sink_names`` that ``script`` can still reach on the XS arm.

    A name is a staged prompt name, or a phase child's sink key or manifest name. When ``sink_names`` is a
    mapping of name to body text, the bodies of reached names are scanned too, to a fixed point.
    """
    text = _live_text(_drop_refused_prompts(_drop_regions(script)))
    reached = _names_in(text, sink_names)
    if isinstance(sink_names, Mapping):
        queue = list(reached)
        while queue:
            body = sink_names[queue.pop()]
            for name in _names_in(body, [n for n in sink_names if n not in reached]):
                reached.add(name)
                queue.append(name)
    return frozenset(reached)


def narrow(sink: dict[str, str], script: str) -> dict[str, str]:
    """``sink`` with only the bodies ``script`` can reach, in the same order."""
    kept = reachable_names(script, sink)
    return {name: text for name, text in sink.items() if name in kept}


def narrow_published(prompts_dir, script: str) -> list[str]:
    """Drop from the published ``prompts_dir`` the bodies ``script`` cannot reach; return their manifest names, sorted.

    The manifest is replaced before any file is unlinked, so it never names a missing file. Nothing is dropped
    when there is no manifest, a body cannot be read, or nothing at all would be kept. A malformed manifest
    raises `ask_staged_prompts.StagedBodyRefused`.
    """
    prompts = Path(prompts_dir)
    with _asp._publish_lock(prompts):
        manifest = _asp._read_manifest(prompts)
        if not manifest:
            return []
        try:
            bodies = {name: _asp.body_path(prompts, name).read_bytes().decode("utf-8") for name in manifest}
        except (OSError, UnicodeDecodeError):
            return []
        kept = reachable_names(script, bodies)
        dropped = sorted(set(manifest) - kept)
        if not kept or not dropped:
            return []
        _asp.write_manifest(prompts, {name: sha for name, sha in manifest.items() if name in kept})
        for name in dropped:
            try:
                _asp.body_path(prompts, name).unlink(missing_ok=True)
            except OSError:
                pass
    return dropped
