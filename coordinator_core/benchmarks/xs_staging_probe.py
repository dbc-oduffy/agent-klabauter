"""Grade one emitted XS run: `--run <run_id>` exits 1 naming each way it breaches the XS staging criterion.

Deliberately shares no code with `xs_prompt_scope`: the probe must not grade the narrowing with its own rule.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES
from coordinator_core.ops.dispatch_emit.script_rename import _split

STATIC_RUN_MAX = 120
BRIEF_FILES = ("requirements.md", "pm-intent.md", "relayed-ask.md")
_XS_LABELS = ("blitz-stage-read", "ledger-replan", "halt-commit")
_NON_XS = re.compile(r"plan|roadmap|blitz|roster|enrich|spine|coordination|objective", re.I)
_REFUSED = re.compile(r"const\s+([\w$]+)\s*=\s*async\s*\(?[\w$]+\)?\s*=>\s*\{\s*throw\s+new\s+Error\(")
_STAND_IN = re.compile(r"const\s+([\w$]+)\s*=\s*\(\s*[\w$]+,\s*[\w$]+\s*\)\s*=>\s*\{?\s*([\w$]+)\(")
#: Launch shapes: `agent(p + rowPrompt(r)` (group 2), `agent(rowPrompt(r, p)` (group 4), and group 4 as the XS arm
#: of a two-form `agent(<is xs> ? rowPrompt(r, p) : ...` (group 3 holds the test).
_LAUNCH = re.compile(
    r"\(\s*'executor'\s*,[^()]*?\(\s*([\w$]+)\s*\)\s*=>\s*[\w$]+\(\s*"
    r"(?:\1\s*\+\s*([\w$]+)\(|([^()?+,]*\?\s*)?([\w$]+)\(\s*[\w$]+\s*,\s*\1\s*\))"
)
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r"}
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


class Script:
    """The delivered script: its code view (strings and comments blanked) and its `const` initializers."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.code = _split(text)[0]
        self.consts: dict[str, tuple[int, int]] = {}
        for m in re.finditer(r"(?<![\w$.])const\s+([\w$]+)\s*=\s*", self.code):
            self.consts.setdefault(m.group(1), (m.end(), self.end(m.end())))

    def end(self, start: int, stops: str = ";,") -> int:
        depth = 0
        for i in range(start, len(self.code)):
            c = self.code[i]
            if c in "([{":
                depth += 1
            elif c in ")]}":
                if depth == 0:
                    return i
                depth -= 1
            elif depth == 0 and c in stops:
                return i
        return len(self.code)

    def terms(self, a: int, b: int) -> list[tuple[int, int]]:
        """The top-level `+` operands of the expression at ``[a, b)``."""
        out = []
        while a < b:
            cut = min(self.end(a, "+"), b)
            out.append((a, cut))
            a = cut + 1
        return out

    def operands(self, a: int, b: int, seen: frozenset = frozenset()) -> list[tuple[str, str]]:
        """``("static", text)`` and ``("value", source)`` operands of the expression at ``[a, b)``."""
        out: list[tuple[str, str]] = []
        for s, e in self.terms(a, b):
            src = self.text[s:e].strip()
            s += len(self.text[s:e]) - len(self.text[s:e].lstrip())
            e = s + len(src)
            lit = re.fullmatch(r"'((?:\\.|[^'\\])*)'|\"((?:\\.|[^\"\\])*)\"", src, re.S)
            staged = re.fullmatch(r"([\w$]+)\(\s*'(p-[0-9a-f]+)'\s*\)", src)
            called = re.fullmatch(r"([\w$]+)(\(\s*\))?", src)
            if lit:
                body = lit.group(1) if lit.group(1) is not None else lit.group(2)
                out.append(("static", re.sub(r"\\(.)", lambda m: _ESCAPES.get(m.group(1), m.group(1)), body, flags=re.S)))
            elif staged:
                out.append(("static", f"Read prompts/{staged.group(2)}.md in full and follow it as the rest of this brief.\n"))
            elif src.startswith("(") and self.end(s + 1, "?") >= e - 1:
                out += self.operands(s + 1, e - 1, seen)
            elif called and called.group(1) in self.consts and called.group(1) not in seen:
                ca, cb = self.consts[called.group(1)]
                arrow = re.match(r"\(\s*\)\s*=>\s*", self.code[ca:cb])
                if bool(arrow) == bool(called.group(2)):
                    out += self.operands(ca + (arrow.end() if arrow else 0), cb, seen | {called.group(1)})
                else:
                    out.append(("value", src))
            else:
                out.append(("value", src))
        return out


def _xs_branch(script: Script, a: int, b: int) -> tuple[int, int]:
    """The XS arm of a `(<test> ? xs : other)` expression at ``[a, b)``; ``[a, b)`` itself when it is no ternary."""
    while a < b and script.code[a].isspace():
        a += 1
    inner = a + 1 if script.code[a : a + 1] == "(" else a
    q = script.end(inner, "?")
    if q >= b or script.code[q] != "?":
        return a, b
    return q + 1, script.end(q + 1, ":")


def launch_operands(script: Script) -> list[tuple[str, str]]:
    """Operands of everything the executor call passes: the placement prefix, then the row prompt."""
    launch = _LAUNCH.search(script.text)
    if launch is None:
        raise ValueError("no executor launch site in the script")
    name = launch.group(2) or launch.group(4)
    row = script.consts.get(name)
    if row is None:
        raise ValueError(f"row prompt {name!r} is not declared")
    head = re.match(r"(?:\(([^()]*)\)|[\w$]+)\s*=>\s*", script.code[row[0] : row[1]])
    if head is None:
        raise ValueError(f"row prompt {name!r} is not an arrow function")
    a = row[0] + head.end()
    prefix: list[tuple[str, str]] = []
    call = re.search(r"return await ([\w$]+)\(\(!r\.brief_path\|\|![\w$]+\)\s*\?", script.text)
    if call is None:
        call = re.search(r"return await ([\w$]+)\(\s*\(\s*!r\.brief_path[^?]*\?", script.text)
    if call:
        colon = script.end(call.end(), ":")
        a_, b_ = colon + 1, script.end(colon + 1, ",")
        if launch.group(3):
            a_, b_ = _xs_branch(script, a_, b_)
        prefix = script.operands(a_, b_)
    if not launch.group(4):
        return prefix + script.operands(a, row[1])
    # The second parameter carries the placement text, which lands where the row prompt concatenates it.
    slot = head.group(1).split(",")[1].split("=")[0].strip()
    body = script.operands(a, row[1], frozenset({slot}))
    if ("value", slot) not in body:
        raise ValueError(f"row prompt {name!r} never uses its placement parameter")
    at = body.index(("value", slot))
    return body[:at] + prefix + body[at + 1 :]


def _static_breaches(operands: list[tuple[str, str]], run_id: str) -> list[str]:
    out: list[str] = []
    seen_value = False
    run = ""
    marker = re.compile(f"{re.escape(run_id)}|{_UUID}")
    for kind, text in [*operands, ("value", "")]:
        pieces = marker.split(text) if kind == "static" else ["", ""]
        for i, piece in enumerate(pieces):
            if i:
                if seen_value and len(run) > STATIC_RUN_MAX:
                    out.append(f"static run of {len(run)} characters after a per-run value: {run[:60]!r}")
                seen_value, run = True, ""
            run += piece
    return out


def _brief_paths(operands: list[tuple[str, str]]) -> set[str]:
    text = "".join(t for _, t in operands)
    found = {name for name in BRIEF_FILES if name in text}
    if re.search(r"\br\.brief_path\b", "".join(t for k, t in operands if k == "value")):
        found.add("r.brief_path")
    return found


def _readers_of(script: Script, name: str) -> list[str]:
    """One verdict per use of body ``name``: "xs", or the label or refusal that makes the use non-XS."""
    refused = set(_REFUSED.findall(script.code))
    refused |= {m.group(1) for m in _STAND_IN.finditer(script.code) if m.group(2) in refused} | {"_xsNoAgent", "_xsNoLeg"}
    queue = [m.start() for m in re.finditer(rf"(?<=['\"`/]){re.escape(name)}(?=['\"`\\]|\.md)", script.text)]
    verdicts: list[str] = []
    followed: set[str] = set()
    while queue:
        at = queue.pop()
        owner = next((n for n, (a, b) in script.consts.items() if a <= at < b and n.startswith("_")), None)
        if owner is not None:
            if owner not in followed:
                followed.add(owner)
                queue += [
                    m.start() for m in re.finditer(rf"(?<![\w$.]){re.escape(owner)}(?![\w$])", script.code)
                    if not re.search(r"const\s+$", script.code[: m.start()][-12:])
                ]
            continue
        verdicts.append(_call_verdict(script, at, refused))
    return verdicts


def _call_verdict(script: Script, at: int, refused: set[str]) -> str:
    depth = 0
    for i in range(at - 1, -1, -1):
        c = script.code[i]
        if c in ")]}":
            depth += 1
        elif c in "([{":
            if depth:
                depth -= 1
            elif c == "(":
                callee = re.search(r"[\w$]+$", script.code[max(0, i - 80) : i])
                if callee and callee.group(0) in refused:
                    return "a refused call"
                args = script.text[i : script.end(i + 1, "")]
                tags = re.findall(r"(?<![\w$])(?:label|phase)\s*:\s*'([^']*)'", args)
                if tags:
                    bad = [t for t in tags if _NON_XS.search(t) and t not in _XS_LABELS]
                    return f"stage {bad[0]!r}" if bad and not set(tags) & set(_XS_LABELS) else "xs"
    return "xs"


def breaches(run_id: str, script_text: str, manifest: dict[str, str]) -> list[str]:
    """Every breach of the XS staging criterion by one run's delivered script and prompt manifest."""
    script = Script(script_text)
    operands = launch_operands(script)
    text = "".join(t for k, t in operands if k == "static")
    out = []
    for name in sorted(manifest):
        verdicts = _readers_of(script, name.rsplit("/", 1)[-1])
        if verdicts and "xs" not in verdicts:
            out.append(f"manifest body {name} is read only by {sorted(set(verdicts))}")
    values = "".join(t for k, t in operands if k == "value")
    out += [f"launch text points at staged prompt {p}" for p in sorted(set(re.findall(r"prompts/[\w~.-]+\.md", text + values)))]
    briefs = _brief_paths(operands)
    if len(briefs) > 1:
        out.append(f"launch text names {len(briefs)} brief paths: {sorted(briefs)}")
    out += _static_breaches(operands, run_id)
    size = len(script_text.encode("utf-8"))
    if size > ASK_SCRIPT_CEILING_BYTES:
        out.append(f"script is {size} bytes, over {ASK_SCRIPT_CEILING_BYTES}")
    return out


def probe_run(root: Path, run_id: str) -> list[str]:
    """`breaches` of the run ``run_id`` under repo ``root``; raises `FileNotFoundError` when it has no script."""
    script = root / "scratch" / "warp" / f"{run_id}.workflow.mjs"
    manifest = root / "state" / "warp" / run_id / "prompts" / "manifest.json"
    bodies = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {}
    return breaches(run_id, script.read_text(encoding="utf-8"), bodies)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="xs_staging_probe", description=__doc__.splitlines()[0])
    parser.add_argument("--run", required=True)
    parser.add_argument("--root", default=".")
    args = parser.parse_args(argv)
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    try:
        found = probe_run(Path(args.root), args.run)
    except (OSError, ValueError) as exc:
        print(f"xs_staging_probe: cannot grade {args.run}: {exc}", file=sys.stderr)
        return 2
    for line in found:
        print(line)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
