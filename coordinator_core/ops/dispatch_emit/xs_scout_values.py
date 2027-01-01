"""Deterministic submit-time scout values for a small, well-named ask, so the size agent is skipped.

`xs_scout_values` reads only cheap local facts (named paths, their line counts, git-grep hit counts of the
named symbols, adjacent test files) and returns the scout's return fields when they say XS, else None, which
leaves today's size agent to run.
"""

from __future__ import annotations

import re
import time
from itertools import islice
from pathlib import Path
from typing import Optional

from coordinator_core.git.run import run_git
from coordinator_core.ops.dispatch_emit.ledger_remaining_paths import named_paths
from coordinator_core.ops.dispatch_emit.prompt_pointer import strip_glued_pointers

#: CPU-time (process time, never wall clock) bar for the whole computation; past it the answer is None (the size agent runs).
BUDGET_SECONDS = 0.4
MAX_ASK_CHARS = 1500
MAX_SOURCE_FILES = 3
MAX_FILE_LINES = 600
MAX_TOTAL_LINES = 1200
MAX_SYMBOLS = 5
MAX_SYMBOL_HIT_FILES = 12
MAX_ADJACENT_SCAN = 50
_EDGES = "`'\"()[]<>{}"
_PUNCT = ".,;:"
_TEST_PATH = re.compile(r"(^|/)(tests?/|test_[^/]*$|[^/]*_test\.py$|[^/]*\.(test|spec)\.[jt]sx?$)")
#: APM ruling surfaces: a change touching one is never sized XS without a size agent's judgment.
SENSITIVE_PATH = re.compile(
    r"(^|/)(hooks?|guards?|bash_guards|install|installs|authz|security|agents|skills|commands|contract|rules|\.claude)(/|$)"
    r"|(^|/)(CLAUDE|AGENTS)\.md$|docs/wiki/|doctrine",
    re.I,
)
_BROAD_ASK = re.compile(
    r"\b(refactor|migrat\w*|redesign\w*|architect\w*|rewrite|investigat\w*|research|roadmap|epic|"
    r"across (the )?(repo|codebase|all)|every (file|caller|call site|module)|all (callers|files|modules|tests)|"
    r"audit|overhaul|new (subsystem|service|engine))\b",
    re.I,
)
#: A slash-joined path token ending in a file extension: its directory and file names are not the ask's wording (`mcp/audit.py` is not an audit).
_PATH_TOKEN = re.compile(r"[\w.\-]*(?:/[\w.\-]+)*/[\w\-]+\.\w+")
_SYMBOL = re.compile(r"`([A-Za-z_][A-Za-z0-9_]{3,})(?:\(\))?`")


def _tokens(text: str) -> list[str]:
    return [t for raw in text.split() if (t := raw.strip(_EDGES + _PUNCT))]


def _is_new_file(root: Path, rel: str) -> bool:
    """A named path with an extension, not on disk, whose parent directory exists: a file the ask creates."""
    target = root / rel
    return bool(Path(rel).suffix) and not target.exists() and target.parent.is_dir()


def _line_count(path: Path) -> Optional[int]:
    if not path.exists():
        return 0
    try:
        with path.open("rb") as handle:
            return sum(1 for _ in handle)
    except OSError:
        return None


def _adjacent_tests(root: Path, sources: list[str]) -> list[str]:
    """Tracked test files named for each source's stem beside it or under a `tests`/`test` directory of its package chain.

    One in-process read of the git index, no spawn and no directory walk; an untracked test is not found, and an
    unreadable index returns [], which leaves the size agent to run.
    """
    from coordinator_core.git import git_state

    try:
        tracked = git_state.read_index_paths(root)
    except (OSError, ValueError):
        return []
    named = sorted(p for p in tracked if "test" in p.rsplit("/", 1)[-1] or ".spec." in p.rsplit("/", 1)[-1])
    found: list[str] = []
    for src in sources:
        rel = Path(src)
        stem = re.escape(rel.stem)
        name_re = re.compile(rf"test_{stem}.*\.py|{stem}_test\.py|{stem}\.test\..*|{stem}\.spec\..*", re.DOTALL)
        here = "" if rel.parent == Path(".") else rel.parent.as_posix()
        homes = [f"{anc.as_posix()}/{sub}/" if anc != Path(".") else f"{sub}/"
                 for anc in (rel.parent, *rel.parent.parents) for sub in ("tests", "test")]
        hits = (
            p for p in named
            if name_re.fullmatch(p.rsplit("/", 1)[-1])
            and (p.rpartition("/")[0] == here or p.startswith(tuple(homes)))
        )
        found.extend(p for p in islice(hits, MAX_ADJACENT_SCAN) if (root / p).is_file())
    return list(dict.fromkeys(found))


def _symbols_hit_files(root: Path, symbols: list[str], paths: list[str]) -> Optional[int]:
    """Files containing any of `symbols`, from the one `git grep` this module spawns; None when git fails.

    The grep is scoped to the top-level entries of the named `paths`: an unscoped grep over a large repo costs
    seconds of child time that `time.process_time` does not see.
    """
    if not symbols:
        return 0
    scope = sorted({Path(p).parts[0] for p in paths})
    res = run_git(["grep", "-l", "-F", "-w", *[a for s in symbols for a in ("-e", s)], "--", *scope], cwd=str(root))
    if res.returncode not in (0, 1):
        return None
    return len([ln for ln in res.stdout.splitlines() if ln.strip()])


def _slug(stem: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-") or "change"


def xs_scout_values(repo_root: str, ask: Optional[str]) -> Optional[dict]:
    """The scout's return fields for `ask` when its cheap local facts say XS, else None.

    Never raises and never spawns an agent: any unreadable input, missing test, sensitive surface, broad
    wording, oversized file or widely referenced symbol returns None, so the size agent decides.
    """
    if not isinstance(ask, str):
        return None
    ask = strip_glued_pointers(ask)
    if not ask.strip() or len(ask) > MAX_ASK_CHARS:
        return None
    prose = _PATH_TOKEN.sub(" ", ask)
    if _BROAD_ASK.search(prose):
        return None
    path_word_only = bool(_BROAD_ASK.search(ask))
    root = Path(repo_root)
    if not root.is_dir():
        return None
    started = time.process_time()
    try:
        paths = [p for p in named_paths(_tokens(ask), root) if (root / p).is_file() or _is_new_file(root, p)]
        if not paths or len(paths) > MAX_SOURCE_FILES + 3:
            return None
        sources = [p for p in paths if not _TEST_PATH.search(p)]
        tests = [p for p in paths if _TEST_PATH.search(p)]
        if not (sources or tests) or len(sources) > (1 if path_word_only else MAX_SOURCE_FILES):
            return None
        if any(SENSITIVE_PATH.search(p) for p in paths):
            return None
        total = 0
        for p in paths:
            lines = _line_count(root / p)
            if lines is None or lines > MAX_FILE_LINES:
                return None
            total += lines
        if total > MAX_TOTAL_LINES:
            return None
        if sources:
            adjacent = _adjacent_tests(root, sources)
            tests = list(dict.fromkeys([*tests, *adjacent]))
        if not tests:
            return None
        symbols = list(dict.fromkeys(_SYMBOL.findall(ask)))[:MAX_SYMBOLS]
        if time.process_time() - started > BUDGET_SECONDS:
            return None
        hits = _symbols_hit_files(root, symbols, paths)
        if hits is None or hits > MAX_SYMBOL_HIT_FILES:
            return None
        if time.process_time() - started > BUDGET_SECONDS:
            return None
    except Exception:  # noqa: BLE001 -- a failed fact means ambiguous: the size agent runs
        return None
    first_sentence = re.split(r"(?<=[.!?])\s", ask.strip(), maxsplit=1)[0].strip()
    intent = first_sentence[:240] or ask.strip()[:240]
    stem = Path((sources or tests)[0]).stem
    writes = list(dict.fromkeys([*sources, *[t for t in tests if t in paths]]))
    return {
        "tshirt": "XS",
        "intent": intent,
        "name": _slug(stem),
        "premise_provenance": "read",
        "premise_evidence": (
            f"deterministic submit-time scan: named {len(paths)} file(s) (new or existing) totalling {total} lines; "
            f"{len(tests)} adjacent test file(s); {len(symbols)} named symbol(s) in at most "
            f"{MAX_SYMBOL_HIT_FILES} files"
        ),
        "exit_criterion": "The change the ask names is made in the named files and tests covering touched files pass.",
        "writes": writes,
    }
