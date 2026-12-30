"""The final over-cap tier: split a composed ask script into a parent driver plus phase children.

`split_over_cap` is the seam `ask_compose._degraded_compose` calls once the spill tier is still over the runner cap.
The parent keeps the longest prefix of top-level statements that fits the cap and runs the children for the rest
through `ask_phase_children.driver_js`. The tail is flattened (`if (COND) { ... }` wrappers become one-shot flag
units, block declarations hoist) and packed into phase children under `ASK_CHILD_CEILING_BYTES`. A child carries the
pure helpers its text references (function and literal declarations, replicated) and receives every other name it
reads as a JSON value (`carried_in`); state it changes returns as `carried_out`.

Traps: a child never calls `workflow()`. A `return` of the tail becomes `_askRet`/`_askDone` and the parent returns
`_askRet`. State carried across the parent/child or child/child boundary must survive `JSON.stringify`: a `Set` or
`Map` travels as an entry array, a name initialised with `new Date/Promise` or assigned a promise refuses the split,
and a `WeakMap`/`WeakSet` read by more than one phase refuses it. Composition is pure: nothing here touches disk.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Mapping

from coordinator_core.ops.dispatch_emit import ask_phase_children as _pc
from coordinator_core.ops.dispatch_emit.js_helper_prune import (
    _references,
    _regex_allowed,
    _skip_regex,
    _skip_string,
    declared_names,
)

#: Parent bytes kept for the manifest, driver and seed expression the split adds.
_PARENT_OVERHEAD = 12288
#: Child bytes kept for the carried-in head, the hoisted names and the return normalisation.
_CHILD_OVERHEAD = 8192
#: An `if (COND) { ... }` statement at least this big is flattened into units.
_FLATTEN_MIN = 64000
DONE_KEY = "_askDone"
RET_KEY = "_askRet"
ARGS_KEY = "_askArgs"
_BLOCK = "_askBlk"
_SER_SUFFIX = "__ser"
_BLOCK_KW = re.compile(r"(?:if|for|while|try|switch|function|async\s+function|class|do|else)\b")
_DECL = re.compile(r"\s*(const|let|var)\s+")
_CONST_DECL = re.compile(r"\s*const\s+")
_FUNCTION = re.compile(r"\s*(?:async\s+)?function\b")
_NON_FN_PAREN = {"if", "for", "while", "switch", "catch", "with", "await"}
_GLOBAL_GUARD = re.compile(r"\s*if\(typeof ([\w$]+)==='undefined'\)globalThis\.\1=")
_NON_JSON_INIT = re.compile(r"=\s*(?:new\s+(?:WeakMap|WeakSet|Date|Promise)\b|\(?\s*async\b[^;]*\)\s*\(\s*\))")
#: Where an identifier starts: after no identifier character and no member dot; the spread `...` is no member dot.
_NAME_START = r"(?<![\w$])(?<!(?<!\.\.)\.)"
#: A builtin function named as a value (`Array.isArray`, `String`): a child redeclares the alias, as JSON drops it.
_BUILTIN_FN = re.compile(r"(?:Array|JSON|Math|Number|Object|String)\.[a-z]\w*$|(?:Array|Boolean|Number|Object|String)$")
_FRESH = re.compile(r"new\s+Weak(?:Map|Set)\s*\(\s*\)$")
_STAGED_READ = re.compile(r"_readStagedPrompt\('([^']+)'\)")
_MUTATORS = (
    r"(?:=(?![=>])|[-+*/%|&^]=|\.\s*(?:push|pop|shift|unshift|splice|sort|reverse|fill|set|add|delete|clear)\s*\("
    r"|\[[^\]\n]*\]\s*=(?!=)|\.[\w$]+\s*=(?!=)|\+\+|--)"
)
_Deliver = Callable[[str], str]
#: The parent's catch for a phase child that throws: the failure becomes a recorded `run_failed` halt the run returns,
#: through `_recordHaltNoToken` when the prefix declares it; a throw in this handler leaves the original error.
_PHASE_FAILURE_JS = (
    "let _phaseMsg='phase child failed: '+String((_phaseErr&&_phaseErr.message)||_phaseErr).slice(0,500);"
    "if(typeof _halted==='undefined'||typeof _runId==='undefined')throw _phaseErr;"
    "_halted={halted:'run_failed',reason:_phaseMsg,sizing:typeof _sizingRel==='undefined'?null:_sizingRel,run_id:_runId};"
    "let _phaseRec=null;try{if(typeof _refireNextAction==='function')_refireNextAction();"
    # external-constraint: the Workflow host has no `engineOp`, so there only the commit agent can write the record.
    "if(typeof _RUN_TOKEN!=='undefined'&&_RUN_TOKEN&&typeof _commitHaltRecord==='function'){"
    "try{_phaseRec=await _commitHaltRecord();}catch(_phaseErr3){_phaseRec={error:'halt-commit leg failed: '+String((_phaseErr3&&_phaseErr3.message)||_phaseErr3).slice(0,300)};}}"
    "if((!_phaseRec||(_phaseRec.committed!==true&&!_phaseRec.already_landed))&&typeof _recordHaltNoToken==='function')"
    "_phaseRec={...(_phaseRec||{}),...((await _recordHaltNoToken())||{})};}catch(_phaseErr2){_phaseRec={error:'halt record not written: '+String((_phaseErr2&&_phaseErr2.message)||_phaseErr2).slice(0,300)};}"
    "return {halted_by:_halted,halt_commit:_phaseRec,sizing:_halted.sizing,run_id:_runId};"
)
#: Script names `_PHASE_FAILURE_JS` reads. Trap: a composed script spells them shortened; `split_over_cap` takes that map.
FAILURE_NAMES = ("_halted", "_runId", "_sizingRel", "_refireNextAction", "_recordHaltNoToken", "_commitHaltRecord", "_RUN_TOKEN")


class SplitRefused(Exception):
    """No split of the script fits the runner cap and the child ceiling, or its state cannot cross a child boundary.
    Its message always starts `SPLIT_REFUSED_PREFIX`."""

    def __init__(self, message: str = "") -> None:
        if not message.startswith(SPLIT_REFUSED_PREFIX):
            message = SPLIT_REFUSED_PREFIX + message
        super().__init__(message)


SPLIT_REFUSED_PREFIX = "no supported split exists: "


class _TailTooBig(Exception):
    """The parent still exceeds the cap with this prefix; a shorter prefix may fit."""


@dataclass(frozen=True)
class SplitResult:
    """A split over-cap script: ``parent`` is the top-level script text, ``children`` maps each
    `ask_phase_children.child_rel` path to that phase child's script text."""

    parent: str
    children: dict[str, str] = field(default_factory=dict)


def _mask(src: str) -> str:
    """``src`` with string, template-text, comment and regex contents blanked to spaces; positions and newlines kept."""
    out = list(src)
    n = len(src)
    i = 0
    stack: list[list] = []

    def blank(a: int, b: int) -> None:
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = src[i]
        if stack and stack[-1][0] == "tpl":
            if c == "\\":
                blank(i, min(i + 2, n))
                i += 2
            elif c == "`":
                stack.pop()
                i += 1
            elif src.startswith("${", i):
                blank(i, i + 1)
                stack.append(["expr", 1])
                i += 2
            else:
                blank(i, i + 1)
                i += 1
            continue
        if c in "'\"":
            j = _skip_string(src, i, c)
            blank(i + 1, j - 1)
            i = j
        elif c == "`":
            stack.append(["tpl"])
            i += 1
        elif src.startswith("//", i):
            j = src.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
        elif c == "/" and _regex_allowed("".join(out[max(0, i - 60) : i])):
            j = _skip_regex(src, i)
            blank(i + 1, j - 1)
            i = j
        else:
            if stack and stack[-1][0] == "expr":
                if c == "{":
                    stack[-1][1] += 1
                elif c == "}":
                    stack[-1][1] -= 1
                    if stack[-1][1] == 0:
                        stack.pop()
            i += 1
    return "".join(out)


def _statements(code: str) -> list[tuple[int, int]]:
    """Spans of the depth-0 statements of masked ``code``: split at `;` and after a block statement's closing `}`."""
    spans: list[tuple[int, int]] = []
    depth = 0
    start = 0
    for i, c in enumerate(code):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            first = _skip_ws(code, start)
            if depth == 0 and c == "}" and (code.startswith("{", first) or _BLOCK_KW.match(code, first)):
                if not re.compile(r"\s*(?:else|catch|finally)\b").match(code, i + 1):
                    spans.append((start, i + 1))
                    start = i + 1
        elif c == ";" and depth == 0:
            spans.append((start, i + 1))
            start = i + 1
    if code[start:].strip():
        spans.append((start, len(code)))
    return spans


def _skip_ws(code: str, i: int) -> int:
    while i < len(code) and code[i] in " \t\r\n":
        i += 1
    return i


def _matching(code: str) -> dict[int, int]:
    """Map each closing bracket index of masked ``code`` to its opening index."""
    stack: list[int] = []
    out: dict[int, int] = {}
    for i, c in enumerate(code):
        if c in "([{":
            stack.append(i)
        elif c in ")]}" and stack:
            out[i] = stack.pop()
    return out


def _depth0_arrow(init: str) -> bool:
    depth = 0
    for i, c in enumerate(init):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0 and init.startswith("=>", i):
            return True
    return False


def _function_valued(init: str) -> bool:
    init = init.strip()
    while init.startswith("(") and _matching(init).get(len(init) - 1) == 0:
        init = init[1:-1].strip()
    return bool(re.match(r"(?:async\s+)?function\b", init)) or (bool(re.match(r"(?:async\b\s*)?[(\w$]", init)) and _depth0_arrow(init))


def _literal_valued(init: str) -> bool:
    init = init.strip()
    return bool(re.match(r"""['"`{\[\d/-]|true\b|false\b|null\b""", init)) and not re.search(r"\bawait\b", init)


@dataclass
class _Unit:
    """One statement of the script: its source, masked source, the names it declares and reads, and how a child carries it.

    ``pure`` units (function and literal declarations) replicate into every child that references them; the others
    run once, in order, inside one child. ``hoist`` names are declared at a child's top and carried out.
    ``regrow`` is the helper that redeclares, in a later phase, the function this unit assigned inside a branch."""

    text: str
    code: str
    declares: tuple[str, ...] = ()
    refs: frozenset[str] = frozenset()
    pure: bool = False
    decl: bool = False
    hoist: tuple[str, ...] = ()
    exec_text: str = ""
    assigns: str = ""
    fresh: bool = False
    regrow: "_Unit | None" = None


def _unit(text: str) -> _Unit:
    code = _mask(text)
    head = code.lstrip()
    decl = _DECL.match(code) is not None
    fn_decl = _FUNCTION.match(code) is not None
    declares = tuple(sorted(declared_names(text))) if decl or fn_decl else ()
    unit = _Unit(text=text, code=code, declares=declares, refs=frozenset(_references(code)), decl=decl or fn_decl)
    unit.exec_text = text
    guard = _GLOBAL_GUARD.match(code)
    unit.pure = fn_decl or guard is not None
    if guard is not None:
        unit.assigns = guard.group(1)
    decl_head = _DECL.match(code)
    if decl_head is not None:
        unit.hoist = declares
        body = _init_of(unit)
        if len(declares) == 1 and body and decl_head.group(1) == "const" and (
            _function_valued(body) or _literal_valued(body) or _BUILTIN_FN.match(body.strip())
        ):
            unit.pure = True
        if len(declares) == 1 and _FRESH.match(body.strip()):
            unit.pure, unit.fresh = True, True
    elif not fn_decl and guard is None:
        m = re.match(r"\s*([A-Za-z_$][\w$]*)\s*=(?![=>])", head)
        if m and _function_valued(head[m.end() :].rstrip().rstrip(";")):
            unit.pure, unit.assigns = True, m.group(1)
    return unit


def _init_of(unit: _Unit) -> str:
    """The masked initialiser text of a single-declarator declaration unit; empty when nothing is assigned."""
    m = _DECL.match(unit.code)
    if m is None:
        return ""
    rest = unit.code[m.end() :]
    eq = re.search(r"(?<![=!<>])=(?![=>])", rest)
    return rest[eq.end() :].rstrip().rstrip(";") if eq else ""


def _strip_decl_keyword(unit: _Unit) -> str:
    """The unit's text run as an assignment: its `const/let/var` keyword dropped; empty when nothing is assigned."""
    m = _DECL.match(unit.code)
    if m is None:
        return unit.text
    rest = unit.text[m.end() :]
    return rest if re.search(r"(?<![=!<>])=(?![=>])", unit.code[m.end() :]) else ""


def _rewrite_returns(text: str) -> str:
    """``text`` with each `return` outside a nested function turned into a break out of the child's block."""
    code = _mask(text)
    close_to_open = _matching(code)
    stack: list[bool] = []
    spans: list[tuple[int, int, str]] = []
    n = len(code)
    i = 0
    while i < n:
        c = code[i]
        if c == "{":
            j = i - 1
            while j >= 0 and code[j] in " \t\r\n":
                j -= 1
            is_fn = False
            if j >= 1 and code[j - 1 : j + 1] == "=>":
                is_fn = True
            elif j >= 0 and code[j] == ")" and j in close_to_open:
                o = close_to_open[j]
                before = code[:o].rstrip()
                if re.search(r"(?<![\w$.])function\s*\*?\s*[\w$]*$", before):
                    is_fn = True
                else:
                    w = re.search(r"([A-Za-z_$][\w$]*)$", before)
                    is_fn = bool(w) and w.group(1) not in _NON_FN_PAREN
            stack.append(is_fn)
        elif c == "}":
            if stack:
                stack.pop()
        elif c == "r" and not any(stack) and code.startswith("return", i):
            prev = code[i - 1] if i else " "
            nxt = code[i + 6] if i + 6 < n else " "
            if not (prev.isalnum() or prev in "_$.") and not (nxt.isalnum() or nxt in "_$"):
                depth = 0
                k = i + 6
                end = term = n
                while k < n:
                    d = code[k]
                    if d in "([{":
                        depth += 1
                    elif d in ")]}":
                        depth -= 1
                        if depth < 0:
                            end = term = k
                            break
                    elif d == ";" and depth == 0:
                        end, term = k, k + 1
                        break
                    k += 1
                expr = text[i + 6 : end].strip()
                spans.append((i, term, f"{{{RET_KEY}=({expr or 'null'});{DONE_KEY}=true;break {_BLOCK};}}"))
                i = term
                continue
        i += 1
    for a, b, rep in reversed(spans):
        text = text[:a] + rep + text[b:]
    return text


def _rename(text: str, mapping: dict[str, str]) -> str:
    """``text`` with each identifier in ``mapping`` renamed; a member name stays, a shorthand property keeps its key."""
    if not mapping:
        return text
    code = _mask(text)
    names = "|".join(re.escape(n) for n in sorted(mapping, key=len, reverse=True))
    out: list[tuple[int, int, str]] = []
    for m in re.finditer(rf"{_NAME_START}({names})(?![\w$])", code):
        a, b = m.span()
        p = a - 1
        while p >= 0 and code[p] in " \t\r\n":
            p -= 1
        q = b
        while q < len(code) and code[q] in " \t\r\n":
            q += 1
        prev = code[p] if p >= 0 else ""
        nxt = code[q] if q < len(code) else ""
        if prev in "{," and nxt == ":":
            continue
        shorthand = prev in "{," and nxt in "},"
        new = mapping[m.group(1)]
        out.append((a, b, f"{m.group(1)}:{new}" if shorthand else new))
    for a, b, rep in reversed(out):
        text = text[:a] + rep + text[b:]
    return text


def _wrapper(unit: _Unit) -> tuple[str, str] | None:
    """``(condition, body)`` for an `if (COND) { BODY }` statement with no else that spans the whole unit."""
    code = unit.code
    m = re.match(r"\s*if\s*\(", code)
    if m is None:
        return None
    pairs = _matching(code)
    opens = {o: c for c, o in pairs.items()}
    po = m.end() - 1
    pc = opens.get(po)
    if pc is None:
        return None
    bo = _skip_ws(code, pc + 1)
    if bo >= len(code) or code[bo] != "{" or opens.get(bo) != len(code.rstrip().rstrip(";")) - 1:
        return None
    return unit.text[po + 1 : pc], unit.text[bo + 1 : opens[bo]]


def _inner_names(body: str, bcode: str) -> list[str]:
    """Names the depth-0 statements of ``body`` declare, one entry per declaration."""
    names: list[str] = []
    for a, b in _statements(bcode):
        u = _unit(body[a:b])
        if u.decl:
            names.extend(u.declares)
    return names


def _count(code: str, name: str) -> int:
    """How many times ``name`` occurs as an identifier (not a member) in masked ``code``."""
    return len(re.findall(rf"{_NAME_START}{re.escape(name)}(?![\w$])", code))


def _count_assigned(code: str, name: str) -> int:
    """How many times masked ``code`` assigns the identifier ``name``, its declaration included."""
    return len(re.findall(rf"{_NAME_START}{re.escape(name)}\s*=(?![=>])", code))


_FN_ASSIGN = re.compile(rf"{_NAME_START}([A-Za-z_$][\w$]*)\s*=(?![=>])\s*(?:async\b\s*)?(?:function\b|\([^()]*\)\s*=>|[\w$]+\s*=>)")


class _Builder:
    """Flattens the tail statements into units, renaming a block-scoped name that would clash or escape its block."""

    def __init__(self, seen: set[str], script_code: str) -> None:
        self.seen = seen
        self.script_code = script_code
        self.units: list[_Unit] = []
        self.flags = 0

    def statement(self, text: str, guard: str | None) -> None:
        unit = _unit(text)
        if unit.code.strip() in ("", ";"):
            return
        wrap = _wrapper(unit) if len(text) >= _FLATTEN_MIN or self._assigns_outer_function(unit) else None
        if wrap is not None and self._flatten(wrap, guard):
            return
        if unit.pure and (guard is None or (unit.decl and not unit.assigns)):
            if unit.hoist:  # `_state_names` may find it reads state: it then runs here, under its guard, as an assignment
                stripped = _strip_decl_keyword(unit)
                unit.exec_text = f"if({guard}){{{stripped}}}" if guard and stripped else stripped
            self.units.append(unit)
        elif unit.decl and unit.hoist:
            stripped = _strip_decl_keyword(unit)
            unit.exec_text = f"if({guard}){{{stripped}}}" if guard and stripped else stripped
            unit.pure = False
            self.units.append(unit)
        else:
            unit.pure = False
            unit.exec_text = f"if({guard}){{{text}}}" if guard else text
            if unit.assigns and guard and _count_assigned(self.script_code, unit.assigns) == 2:
                unit.regrow = _unit(f"let {unit.assigns}=null;{unit.exec_text}")
                unit.regrow.pure = True
            self.units.append(unit)

    def _assigns_outer_function(self, unit: _Unit) -> bool:
        """True when a block assigns a function to a name declared outside it: a later phase can redeclare it only from a unit of its own."""
        if unit.decl or unit.assigns:
            return False
        return any(m.group(1) in self.seen for m in _FN_ASSIGN.finditer(unit.code))

    def _flatten(self, wrap: tuple[str, str], guard: str | None) -> bool:
        cond, body = wrap
        bcode = _mask(body)
        inner = _inner_names(body, bcode)
        self.flags += 1
        flag = f"_askW{self.flags}"
        clash = {
            n: f"{n}__{flag[1:]}"
            for n in inner
            if "__askW" not in n and (inner.count(n) > 1 or n in self.seen or _count(self.script_code, n) != _count(bcode, n))
        }
        if clash:
            body = _rename(body, clash)
            bcode = _mask(body)
            inner = _inner_names(body, bcode)
        parts = [body[a:b] for a, b in _statements(bcode)]
        if len(set(inner)) != len(inner) or any(n in self.seen for n in inner):
            self.flags -= 1
            return False
        self.seen.update(inner)
        test = f"!!({cond})" if guard is None else f"{guard}&&!!({cond})"
        flag_unit = _unit(f"const {flag}={test};")
        flag_unit.pure = False
        flag_unit.exec_text = f"{flag}={test};"
        self.units.append(flag_unit)
        for part in parts:
            self.statement(part, flag)
        return True


def _mark_const_aliases(units: list[_Unit]) -> None:
    """Make `const A=B;` pure when `B` is a pure const of the script, so a child redeclares both.

    Trap: carried as state, an alias of a shared regex const (`_RXn`) crosses as JSON and arrives as `{}`."""
    consts = {u.hoist[0] for u in units if u.pure and not u.fresh and len(u.hoist) == 1 and _CONST_DECL.match(u.code)}
    grew = True
    while grew:
        grew = False
        for u in units:
            if u.pure or len(u.hoist) != 1 or u.exec_text != u.text or not _CONST_DECL.match(u.code):
                continue
            if _init_of(u).strip() in consts:
                u.pure = grew = True
                consts.add(u.hoist[0])


def _state_names(units: list[_Unit], script_code: str) -> set[str]:
    """Names declared by non-pure units, grown until no pure literal declaration is mutated or reads one of them.

    A name a pure statement assigns a function to is function-valued state: its `let X=null` declaration is pure too."""
    _mark_const_aliases(units)
    fn_names = {u.assigns for u in units if u.assigns}
    for u in units:
        if u.hoist and not u.pure and not u.exec_text.lstrip().startswith("if(") and set(u.hoist) <= fn_names:
            u.pure = True
    state: set[str] = set()
    for u in units:
        if not u.pure:
            state.update(u.hoist)
    pure = [u for u in units if u.pure and u.hoist and not u.assigns and not u.fresh and not _function_valued(_init_of(u))]
    for u in pure:
        if u.hoist[0] in fn_names and _count_assigned(script_code, u.hoist[0]) == 1 + sum(o.assigns == u.hoist[0] for o in units):
            continue  # invariant: every assignment but the declaration is a function the child redeclares
        if re.search(rf"(?<!const )(?<!let )(?<!var ){_NAME_START}{re.escape(u.hoist[0])}\s*{_MUTATORS}", script_code):
            u.pure = False
            state.update(u.hoist)
    changed = True
    while changed:
        changed = False
        for u in pure:
            if u.pure and u.refs & state:
                u.pure = False
                state.update(u.hoist)
                changed = True
    return state


def split_over_cap(
    script: str,
    sink: dict,
    record_dir: str,
    *,
    repo_root: str | None = None,
    cap: int | None = None,
    short_names: Mapping[str, str] | None = None,
) -> SplitResult:
    """Split the over-cap ``script`` into a parent driver and phase children, each child under `ASK_CHILD_CEILING_BYTES`.

    ``sink`` is the staged-prompt sink the compose filled; ``record_dir`` is the run's repo-relative POSIX record dir;
    ``repo_root`` seeds the driver's root key; ``cap`` is the runner cap the parent must fit (default the emit cap).
    ``short_names`` maps each of `FAILURE_NAMES` the compose shortened to its spelling in ``script``.
    Nothing is dropped: every staged body stays in ``sink`` and every tail statement lands in exactly one child.
    Raises `SplitRefused` when no split fits or carried state cannot cross a child boundary.
    """
    from coordinator_core.ops.dispatch_emit import emit as _emit
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script

    cap = _emit._WORKFLOW_SCRIPT_BYTE_CAP if cap is None else cap
    missing = sorted({n for n in _STAGED_READ.findall(script) if n not in sink})
    if missing:
        raise SplitRefused(f"staged prompt {missing[0]!r} is read by the script but absent from the sink")
    spans = _statements(_mask(script))
    if not spans:
        raise SplitRefused("the script has no statements to split")
    tops = [_unit(script[a:b]) for a, b in spans]
    seen = {n for u in tops for n in u.declares}
    failure_js = _rename(_PHASE_FAILURE_JS, dict(short_names or {}))
    cut = _largest_prefix(script, spans, cap, deliver_script)
    cut = _uncrossed_cut(tops, cut)
    last_error = "no prefix of the script fits the runner cap"
    while cut > 0:
        try:
            return _split_at(script, spans, tops, cut, seen, record_dir, repo_root, cap, deliver_script, failure_js)
        except _TailTooBig as exc:
            last_error = str(exc)
            cut = _uncrossed_cut(tops, cut - 1)
    raise SplitRefused(last_error)


def _largest_prefix(script: str, spans: list[tuple[int, int]], cap: int, deliver: _Deliver) -> int:
    """The number of leading statements whose delivered size, plus the split's overhead, fits ``cap``."""
    lo, hi = 0, len(spans)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        size = len(deliver(script[: spans[mid - 1][1]]).encode("utf-8")) + _PARENT_OVERHEAD
        if size <= cap:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _assigns_function(code: str, name: str) -> bool:
    """True when masked ``code`` assigns ``name`` an arrow or a `function`."""
    return any(m.group(1) == name for m in _FN_ASSIGN.finditer(code))


def _uncrossed_cut(tops: list[_Unit], cut: int) -> int:
    """The largest cut at or below ``cut`` that leaves no function assigned inside a parent statement for the tail to call.

    A phase redeclares a function its own statement assigns; one assigned inside a branch cannot cross as JSON."""
    names = {n for u in tops for n in u.declares}
    spans = []
    for h, u in enumerate(tops):
        if u.pure or u.decl:
            continue
        for n in {m.group(1) for m in _FN_ASSIGN.finditer(u.code)} & names:
            readers = [r for r, other in enumerate(tops) if r > h and not other.pure and n in other.refs]
            if readers:
                spans.append((h, readers[-1]))
    while any(h < cut <= r for h, r in spans):
        cut = min(h for h, r in spans if h < cut <= r)
    return cut


def _keyed_by_promises(code: str, name: str) -> bool:
    """True when every `name.set(k,` of masked ``code`` keys on a `const k` holding an `async function` call's promise.

    invariant: a promise never crosses a phase, so each phase only looks up keys it set itself and a fresh map serves it."""
    for write in re.finditer(rf"{_NAME_START}{re.escape(name)}\s*\.\s*(?:set|add)\s*\(\s*([\w$]+)?", code):
        made = re.findall(rf"\bconst\s+{re.escape(write.group(1) or '')}\s*=\s*(?:([\w$]+)\s*\()?", code[: write.start()]) if write.group(1) else []
        if not made or not made[-1] or not re.search(rf"\basync\s+function\s+{re.escape(made[-1])}\s*\(", code):
            return False
    return True


def _ser_key(name: str) -> str:
    """The carried key a `Set`/`Map` named ``name`` travels under: its entries as a JSON array."""
    return name + _SER_SUFFIX


def _ser_kinds(script: str) -> dict[str, str]:
    """Names initialised `new Set(`/`new Map(`, or through a const the script declares as `(a)=>new Set(a)`, mapped to that constructor."""
    code = _mask(script)
    kinds = {m.group(1): m.group(2) for m in re.finditer(rf"{_NAME_START}([A-Za-z_$][\w$]*)\s*=\s*new\s+(Set|Map)\b", code)}
    for alias, kind in re.findall(r"\bconst\s+([\w$]+)\s*=\s*\(\w+\)\s*=>\s*new\s+(Set|Map)\(\w+\)\s*;", code):
        for m in re.finditer(rf"{_NAME_START}([A-Za-z_$][\w$]*)\s*=\s*{re.escape(alias)}\(", code):
            kinds[m.group(1)] = kind
    return kinds


def _non_json_names(script: str) -> set[str]:
    """Names the script initialises or assigns a value `JSON.stringify` cannot carry."""
    code = _mask(script)
    return {m.group(1) for m in re.finditer(rf"{_NAME_START}([A-Za-z_$][\w$]*)\s*" + _NON_JSON_INIT.pattern, code)}


def _assemble(hoisted: list[str], pure_text: str, exec_parts: list[str]) -> str:
    head = "".join(f"let {n};" for n in hoisted) + ("\n" if hoisted else "")
    body = "\n".join(_ensure_statement_break(p.strip()) for p in exec_parts if p.strip())
    return f"{head}{pure_text}\n{_BLOCK}:{{if({DONE_KEY})break {_BLOCK};\n{body}\n}}\n"


def _ensure_statement_break(text: str) -> str:
    return (";" + text) if text[:1] in "([`+-/" else text


def _split_at(
    script: str,
    spans: list[tuple[int, int]],
    tops: list[_Unit],
    cut: int,
    seen: set[str],
    record_dir: str,
    repo_root: str | None,
    cap: int,
    deliver: _Deliver,
    failure_js: str,
) -> SplitResult:
    """The split keeping the first ``cut`` statements in the parent; `_TailTooBig` when that parent is still over ``cap``."""
    prefix = script[: spans[cut - 1][1]]
    builder = _Builder(set(seen), _mask(script))
    for a, b in spans[cut:]:
        builder.statement(script[a:b], None)
    tail = builder.units
    if not tail:
        raise SplitRefused("the split's tail is empty")
    all_units = [*tops[:cut], *tail]
    state = _state_names(all_units, _mask(script))
    prefix_names = {n for u in tops[:cut] for n in u.hoist if not u.pure}
    pure_defs: dict[str, list[_Unit]] = {}
    order = {id(u): k for k, u in enumerate(all_units)}
    order.update({id(u.regrow): k for k, u in enumerate(all_units) if u.regrow is not None})
    for u in all_units:
        if u.pure:
            for n in (*u.declares, *((u.assigns,) if u.assigns else ())):
                pure_defs.setdefault(n, []).append(u)
    non_json = _non_json_names(script)
    sers = _ser_kinds(script)
    ser_keys = {_ser_key(s) for s in sers}
    fresh = {n for u in all_units if u.fresh for n in u.declares}
    bodies: list[tuple[str, set[str], set[str]]] = []
    group_refs: list[set[str]] = []
    group_units: list[list[_Unit]] = []
    group_regrown: list[set[str]] = []
    for units, helpers in _pack(tail, pure_defs, state, order):
        hoisted = [n for u in units for n in u.hoist]
        refs: set[str] = set()
        exec_parts: list[str] = []
        for u in units:
            ex = _rewrite_returns(u.exec_text)
            exec_parts.append(ex)
            refs |= set(_references(_mask(ex)))
        pure_text = "\n".join(h.text.strip() for h in helpers)
        for h in helpers:
            refs |= set(h.refs)
        regrown = {n for h in helpers for n in h.declares if n in state}
        needs = {r for r in refs if r in state and r not in regrown}
        group_regrown.append(regrown)
        if "args" in refs:
            exec_parts = [_rename(p, {"args": ARGS_KEY}) for p in exec_parts]
            pure_text = _rename(pure_text, {"args": ARGS_KEY})
            needs.add(ARGS_KEY)
        group_refs.append(refs)
        group_units.append(units)
        bodies.append((_assemble(hoisted, pure_text, exec_parts), needs, set(hoisted)))
    for n in sorted(state):
        homes = [i for i, units in enumerate(group_units) if any(_assigns_function(_mask(u.exec_text), n) for u in units)]
        if homes and any(n in refs and n not in group_regrown[i] for i, refs in enumerate(group_refs) if i > homes[0]):
            raise SplitRefused(f"function {n!r} is assigned in one split phase and called in another")
    for n in sorted(fresh):
        if sum(n in refs for refs in group_refs) > 1 and not _keyed_by_promises(_mask(script), n):
            raise SplitRefused(f"{n!r} is a per-script WeakMap/WeakSet that more than one split phase reads")
    later = [set().union(*(b[1] for b in bodies[i + 1 :])) for i in range(len(bodies))]
    phase_groups: list[_pc.PhaseGroup] = []
    for gi, (body, needs, hoisted) in enumerate(bodies):
        for n in (needs | hoisted) & non_json & state:
            raise SplitRefused(f"state {n!r} is not JSON and is read by a split phase")
        for n in hoisted & set(sers) & later[gi]:
            raise SplitRefused(f"{sers[n]} {n!r} is declared in a split phase and read by a later one")
        ser_in = sorted((needs - hoisted) & set(sers))
        head = "".join(f"let {n}=new {sers[n]}({_ser_key(n)});\n" for n in ser_in)

        def keys(names: set[str]) -> set[str]:
            return {_ser_key(n) if n in sers else n for n in names}

        carried_in = sorted(keys(needs - hoisted) | {DONE_KEY, RET_KEY})
        produced = keys((needs | hoisted) & later[gi])
        carried_out = sorted(produced | {DONE_KEY, RET_KEY})
        norm = "".join(f"{_ser_key(n)}=[...{n}];" for n in sorted(n for n in ser_in if _ser_key(n) in produced))
        phase_groups.append(
            _pc.PhaseGroup(f"stage-{gi + 1}", head + body + norm + "\n", tuple(carried_in), tuple(carried_out))
        )
    seed: set[str] = set()
    produced_names = {DONE_KEY, RET_KEY}
    for g in phase_groups:
        for n in g.carried_in:
            if n in produced_names or n == ARGS_KEY:
                continue
            origin = n[: -len(_SER_SUFFIX)] if n in ser_keys else n
            if origin not in prefix_names:
                raise SplitRefused(f"phase {g.name} reads {n!r}, which neither the parent nor an earlier phase declares")
            seed.add(n)
        produced_names.update(g.carried_out)
    uses_args = any(ARGS_KEY in g.carried_in for g in phase_groups)
    prelude_args: dict[str, object] = {_pc.REPO_ROOT_KEY: repo_root or "", DONE_KEY: False, RET_KEY: None}
    prelude_args.update({n: None for n in sorted(seed)})
    if uses_args:
        prelude_args[ARGS_KEY] = None
    try:
        parent, files = _pc.split(prefix, phase_groups, record_dir, prelude_args, deliver=deliver)
    except ValueError as exc:
        raise SplitRefused(str(exc)) from None
    seed_items = [f"{n}:[...{n[: -len(_SER_SUFFIX)]}]" if n in ser_keys else f"{n}:{n}" for n in sorted(seed)]
    if uses_args:
        seed_items.append(f"{ARGS_KEY}:typeof args==='undefined'?undefined:args")
    ret_line = "return JSON.stringify(await _runPhaseChildren(_PHASE_MANIFEST, args));\n"
    if not parent.endswith(ret_line):
        raise SplitRefused("the parent driver's return line changed shape")
    parent = (
        parent[: -len(ret_line)]
        + "let _askSt;try{_askSt=await _runPhaseChildren(_PHASE_MANIFEST,Object.assign({},"
        + f"typeof args==='object'&&args?args:{{}},{{{','.join(seed_items)}}}));}}catch(_phaseErr){{{failure_js}}}\n"
        + f"return _askSt.{RET_KEY};\n"
    )
    size = len(deliver(parent).encode("utf-8"))
    if size > cap:
        raise _TailTooBig(f"the parent is {size} bytes after the split, over the {cap}-byte cap")
    return SplitResult(parent=parent, children=files)


def _pack(
    tail: list[_Unit], pure_defs: dict[str, list[_Unit]], state: set[str], order: dict[int, int]
) -> list[tuple[list[_Unit], list[_Unit]]]:
    """Greedy groups of tail flow units: each ``(units, helpers)`` fits `ASK_CHILD_CEILING_BYTES` with its replicated pure helpers.
    A function an earlier group assigned inside a branch joins the helpers as its `regrow` unit.

    Raises `SplitRefused` when one unit and the helpers it needs alone exceed the ceiling."""
    budget = _pc.ASK_CHILD_CEILING_BYTES - _CHILD_OVERHEAD
    groups: list[tuple[list[_Unit], list[_Unit]]] = []
    units: list[_Unit] = []
    helpers: dict[int, _Unit] = {}
    size = 0
    regrow: dict[str, _Unit] = {}

    def closure(seed_refs: set[str]) -> dict[int, _Unit]:
        add: dict[int, _Unit] = {}
        queue = list(seed_refs)
        seen_names: set[str] = set()
        while queue:
            name = queue.pop()
            if name in seen_names or (name in state and name not in regrow):
                continue
            seen_names.add(name)
            for h in (regrow[name],) if name in regrow else pure_defs.get(name, ()):
                if id(h) not in helpers and id(h) not in add:
                    add[id(h)] = h
                    queue.extend(h.refs)
        return add

    for u in tail:
        if u.pure:
            continue
        own = len(u.exec_text.encode("utf-8"))
        wanted = set(u.refs) | set(_references(_mask(u.exec_text)))
        add = closure(wanted)
        extra = sum(len(h.text.encode("utf-8")) for h in add.values())
        if units and size + own + extra > budget:
            groups.append((units, sorted(helpers.values(), key=lambda h: order[id(h)])))
            regrow.update({p.assigns: p.regrow for p in units if p.regrow is not None})
            units, helpers, size = [], {}, 0
            add = closure(wanted)
            extra = sum(len(h.text.encode("utf-8")) for h in add.values())
        if own + extra > budget:
            raise SplitRefused(f"one phase group needs {own + extra} bytes, over the {_pc.ASK_CHILD_CEILING_BYTES}-byte child ceiling")
        units.append(u)
        helpers.update(add)
        size += own + extra
    if units:
        groups.append((units, sorted(helpers.values(), key=lambda h: order[id(h)])))
    return groups
