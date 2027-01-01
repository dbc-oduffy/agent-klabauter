"""Requirement-coverage engine: do an instrument's roots and match rule reach every site the requirement covers."""
from __future__ import annotations

import ast
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional, cast

from coordinator_core.roadmap import census
from coordinator_core.verify_coverage.contract import (
    COVERED,
    REQUIREMENT_SCOPE_UNDECLARED,
    REQUIREMENT_SCOPE_UNDECLARED_REMEDY,
    SCOPE_SMALLER_THAN_REQUIREMENT,
    UNCHECKABLE,
    CoverageReport,
    RequirementScope,
    screen_pattern,
)
from coordinator_core.win_portability import no_console_creationflags

SITES_TIMEOUT_S = 1.0
MATCH_SCAN_BUDGET_S = 0.5
_MATCH_TEXT_CAP = 32 * 1024
_ROOT_NAME = re.compile(r"^(ROOT\w*|SEARCH_\w*)$")
_MATCH_NAME = re.compile(r"^(MATCH\w*|\w*_MATCH|\w*PATTERN\w*|\w*REGEX\w*)$")
_SHELL_PUNCT = frozenset("|&;()<>")
_GLOB = re.compile(r"[*?\[$`]")
_SITE_LINE = re.compile(r"^((?:[A-Za-z]:)?[^:]*)(?::(.*))?$")
_LINE_NO = re.compile(r"^\d+:(.*)$", re.DOTALL)


def _norm(path: str, repo_root: Path) -> str:
    p = path.strip().replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", p) or p.startswith("/"):
        try:
            p = Path(p).resolve().relative_to(repo_root.resolve()).as_posix()
        except (ValueError, OSError):
            return p
    while p.startswith("./"):
        p = p[2:]
    p = p.rstrip("/")
    return "" if p == "." else p


def _string_leaves(node: ast.AST) -> Optional[list[str]]:
    """Every string literal in a str/tuple/list/set expression (also inside `Path("x")`), else None."""
    if isinstance(node, ast.Constant):
        return [node.value] if isinstance(node.value, str) else None
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        out: list[str] = []
        for elt in node.elts:
            sub = _string_leaves(elt)
            if sub is None:
                return None
            out.extend(sub)
        return out
    if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) in (
        "Path",
        "PurePath",
        "PurePosixPath",
    ):
        parts: list[str] = []
        for arg in node.args:
            sub = _string_leaves(arg)
            if sub is None:
                return None
            parts.extend(sub)
        return ["/".join(parts)] if parts and not node.keywords else None
    return None


def _ast_roots(tree: ast.Module) -> list[str]:
    roots: list[str] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            value = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value:
            names, value = [stmt.target.id], stmt.value
        else:
            continue
        if not any(_ROOT_NAME.match(n) for n in names):
            continue
        leaves = _string_leaves(value)
        if leaves:
            roots.extend(leaves)
    return roots


def _regex_literal(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) == "compile" and node.args:
        node = node.args[0]
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _ast_match(tree: ast.Module) -> Optional[str]:
    """The instrument's own module-level match constants (a str or `re.compile(str)`), alternated; None when absent."""
    rules: list[str] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            value = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value:
            names, value = [stmt.target.id], stmt.value
        else:
            continue
        if not any(_MATCH_NAME.match(n) for n in names):
            continue
        literal = _regex_literal(value)
        if literal is None:
            continue
        try:
            re.compile(literal)
        except re.error:
            continue
        rules.append(literal)
    if not rules:
        return None
    return rules[0] if len(rules) == 1 else "|".join(f"(?:{r})" for r in rules)


_REDIRECTS = frozenset({">", ">>", "&>", "&>>", ">&"})


def _resolve_exe(name: str) -> Optional[str]:
    head = Path(name).name
    if head in census._PY_HEADS:
        return sys.executable
    found = shutil.which(name)
    if found is None or (sys.platform == "win32" and "system32" in found.lower().replace("\\", "/")):
        return None
    return found


def _quoted_in(command: str, token: str) -> bool:
    return f"'{token}'" in command or f'"{token}"' in command


def _expand(token: str, command: str, cwd: Path) -> Optional[list[str]]:
    """The args a shell would hand over for one token; None when it needs a shell (variables)."""
    if "$" in token or "`" in token:
        return None
    if not _GLOB.search(token) or _quoted_in(command, token):
        return [token]
    try:
        hits = sorted(p.relative_to(cwd).as_posix() for p in cwd.glob(token)) if not Path(token).is_absolute() else []
    except (ValueError, NotImplementedError, OSError):
        return [token]
    return hits or [token]


def _builtin(argv: list[str], data: str) -> Optional[tuple[str, int]]:
    """In-process wc -l / head / sort / uniq over piped text, so a bare Windows host needs no coreutils."""
    head, args = Path(argv[0]).name, argv[1:]
    lines = data.splitlines()
    if head == "wc" and args == ["-l"]:
        return f"{len(lines)}\n", 0
    if head == "sort" and set(args) <= {"-u"}:
        out = sorted(set(lines)) if args else sorted(lines)
        return "".join(x + "\n" for x in out), 0
    if head == "uniq" and not args:
        out = [x for i, x in enumerate(lines) if i == 0 or x != lines[i - 1]]
        return "".join(x + "\n" for x in out), 0
    if head == "head":
        n = 10
        if len(args) == 2 and args[0] == "-n" and args[1].isdigit():
            n = int(args[1])
        elif len(args) == 1 and re.fullmatch(r"-\d+", args[0]):
            n = int(args[0][1:])
        elif args:
            return None
        return "".join(x + "\n" for x in lines[:n]), 0
    return None


def _parse_sequence(command: str) -> Optional[list[tuple[str, list[list[str]]]]]:
    """[(operator before, pipeline stages)] with redirects to /dev/null dropped; None when not a plain pipeline."""
    try:
        lex = shlex.shlex(census._newlines_as_separators(command), posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return None
    cleaned: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in _REDIRECTS:
            if cleaned and cleaned[-1].isdigit():
                cleaned.pop()
            i += 2
            continue
        if tok == "<" or (set(tok) <= _SHELL_PUNCT and tok not in census._SEPARATORS):
            return None
        cleaned.append(tok)
        i += 1
    sequence: list[tuple[str, list[list[str]]]] = []
    op, stages = ";", [[]]
    for tok in cleaned:
        if tok == "|":
            stages.append([])
        elif tok in ("&&", "||", ";"):
            sequence.append((op, [s for s in stages if s]))
            op, stages = tok, [[]]
        else:
            stages[-1].append(tok)
    sequence.append((op, [s for s in stages if s]))
    return [(o, st) for o, st in sequence if st]


def _run_sites(command: str, repo_root: Path) -> tuple[Optional[str], str]:
    """(stdout, reason): the census-form command run without a shell; stdout None when it cannot be read."""
    sequence = _parse_sequence(command)
    if sequence is None:
        return None, "sites_command needs a shell construct this runner does not execute"
    deadline = time.monotonic() + SITES_TIMEOUT_S
    cwd = Path(repo_root)
    out_parts: list[str] = []
    rc = 0
    for op, stages in sequence:
        if (op == "&&" and rc != 0) or (op == "||" and rc == 0):
            continue
        data = ""
        rc = 0
        for index, stage in enumerate(stages):
            if Path(stage[0]).name == "cd":
                target = Path(stage[1].replace("\\", "/")) if len(stage) > 1 else cwd
                cwd = target if target.is_absolute() else cwd / target
                data = ""
                continue
            argv: list[str] = []
            for tok in stage:
                expanded = _expand(tok, command, cwd)
                if expanded is None:
                    return None, f"sites_command argument {tok!r} needs shell expansion"
                argv.extend(expanded)
            built = _builtin(argv, data)
            if built is not None:
                data, rc = built
                continue
            exe = _resolve_exe(argv[0])
            if exe is None:
                return None, f"sites_command head {argv[0]!r} is not available on this host"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, f"sites_command exceeded {SITES_TIMEOUT_S}s"
            try:
                proc = subprocess.run(
                    [exe, *argv[1:]],
                    cwd=str(cwd),
                    input=data if index else None,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=remaining,
                    check=False,
                    **no_console_creationflags(),
                )
            except subprocess.TimeoutExpired:
                return None, f"sites_command exceeded {SITES_TIMEOUT_S}s"
            except OSError as exc:
                return None, f"sites_command could not start: {exc}"
            data, rc = proc.stdout or "", proc.returncode
        out_parts.append(data)
    stdout = "".join(out_parts)
    if not stdout.strip():
        return None, f"sites_command printed no site (exit {rc})"
    return stdout, ""


def _parse_sites(stdout: str, repo_root: Path) -> list[tuple[str, str]]:
    """(repo-relative path, inline content) per distinct site line, in output order."""
    seen: dict[str, str] = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        m = _SITE_LINE.match(line)
        path = _norm(m.group(1), repo_root) if m else ""
        if not path:
            continue
        rest = (m.group(2) or "") if m else ""
        ln = _LINE_NO.match(rest)
        content = ln.group(1) if ln else rest
        seen[path] = (seen.get(path, "") + "\n" + content) if path in seen else content
    return list(seen.items())


def _under(path: str, roots: list[str]) -> bool:
    return any(r == "" or path == r or path.startswith(r + "/") for r in roots)


def _read_text(repo_root: Path, rel: str) -> str:
    try:
        with open(repo_root / rel, "rb") as fh:
            return fh.read(_MATCH_TEXT_CAP).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _report(
    verdict: str,
    sites: list[str],
    roots: list[str],
    match: Optional[str],
    missed: list[str],
    detail: str = "",
) -> CoverageReport:
    report: dict[str, Any] = {
        "verdict": verdict,
        "requirement_sites": sites,
        "instrument_roots": roots,
        "instrument_match": match,
        "missed_sites": missed,
    }
    if detail:
        report["detail"] = detail
    return cast(CoverageReport, report)


def _requirement_sites(command: str, repo_root: Path) -> tuple[list[tuple[str, str]], str]:
    """(sites, reason): the scope's census, screened and run; reason is non-empty exactly when sites is empty."""
    refusal = census.screen(command, repo_root)
    if refusal is not None:
        return [], f"sites_command refused: {refusal}"
    stdout, reason = _run_sites(command, repo_root)
    if stdout is None:
        return [], reason
    parsed = _parse_sites(stdout, repo_root)
    return parsed, "" if parsed else "sites_command printed no site path"


def instrument_coverage(
    instrument_source: str,
    filename: str,
    scope: Any,
    repo_root: "Path | str",
) -> CoverageReport:
    """Verdict on whether the instrument's own roots, and the declared `match` rule, reach every requirement site.

    invariant: roots and match are read from the instrument's AST; the declared match applies too and a site must pass both.
    invariant: a usable scope whose census succeeds lists its requirement sites on every verdict, whatever the instrument declares.
    """
    if scope is None:
        return _report(REQUIREMENT_SCOPE_UNDECLARED, [], [], None, [], REQUIREMENT_SCOPE_UNDECLARED_REMEDY)
    root = Path(repo_root)
    try:
        spec = scope if isinstance(scope, RequirementScope) else RequirementScope.from_dict(scope)
    except ValueError as exc:
        return _report(UNCHECKABLE, [], [], None, [], f"requirement_scope unusable: {exc}")

    parsed, census_reason = _requirement_sites(spec.sites_command, root)
    sites = [p for p, _ in parsed]
    declared = [_norm(r, root) for r in spec.roots]

    def unread(why: str) -> CoverageReport:
        detail = f"{why}; {census_reason}" if census_reason else why
        return _report(UNCHECKABLE, sites, declared, spec.match, [], detail)

    if not filename.lower().endswith(".py"):
        return unread(f"{filename!r} is not Python; roots unread")
    try:
        tree = ast.parse(instrument_source, filename=filename)
    except (SyntaxError, ValueError) as exc:
        return unread(f"not readable as Python ({exc.__class__.__name__})")
    found = [_norm(r, root) for r in _ast_roots(tree)]
    if not found:
        return unread(
            "instrument lacks a module-level ROOT*/SEARCH_* string-literal constant"
        )
    roots = list(dict.fromkeys(found))
    own_match = _ast_match(tree)
    instrument_match = own_match if own_match is not None else spec.match
    if census_reason:
        return _report(UNCHECKABLE, [], roots, instrument_match, [], census_reason)

    patterns = list(dict.fromkeys(m for m in (own_match, spec.match) if m is not None))
    for m in patterns:
        refusal = screen_pattern(m)
        if refusal is not None:
            return _report(UNCHECKABLE, sites, roots, instrument_match, [], f"match {m!r} {refusal}")
    rules = [re.compile(m) for m in patterns]
    missed: list[str] = []
    scan_deadline = time.monotonic() + MATCH_SCAN_BUDGET_S
    for path, content in parsed:
        if not _under(path, roots):
            missed.append(path)
        elif rules:
            if time.monotonic() > scan_deadline:
                return _report(
                    UNCHECKABLE, sites, roots, instrument_match, [], f"match scan exceeded {MATCH_SCAN_BUDGET_S}s"
                )
            body: Optional[str] = None
            for r in rules:
                if r.search(path) or r.search(content[:_MATCH_TEXT_CAP]):
                    continue
                if body is None:
                    body = _read_text(root, path)
                if not r.search(body[:_MATCH_TEXT_CAP]):
                    missed.append(path)
                    break
    verdict = SCOPE_SMALLER_THAN_REQUIREMENT if missed else COVERED
    return _report(verdict, sites, roots, instrument_match, missed)
