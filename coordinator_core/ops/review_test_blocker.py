"""The failing-test blocker: one failing node id plus its message, as a halt's gap line.

Zero spawns; the only I/O is an mtime-cached read of a failing node's module to detect
designed_red. The JS fragment in `ask_compose` mirrors `from_reverify`,
`own_diff_blockers` and `gap_line` (the halt is built in the emitted script); the constants are
what Python imports. `TestBlocker`/`from_reverify`/`own_diff_blockers` are the reference the JS
must match.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, FrozenSet, List, Mapping, Optional, Tuple

TEST_BLOCKER = "failing_test"
FAILING_DETAIL_FIELD = "failing_detail"
OWN_DIFF_PATHS_FIELD = "review_declared_paths"
_MAX_MESSAGE = 300


@dataclass(frozen=True)
class TestBlocker:
    __test__ = False

    node_id: str
    message: str = ""

    def gap_line(self) -> str:
        """`<node_id>: <first line of message, at most 300 chars>`."""
        lines = self.message.strip().splitlines()
        return f"{self.node_id}: {lines[0].strip()[:_MAX_MESSAGE] if lines else ''}"


#: pytest's answer for a node id the file no longer holds (renamed or removed): "ERROR: not found: <id>".
#: A "fixture 'x' not found" line is a real failure and never matches. The JS mirror repeats this pattern.
NOT_FOUND_RE = re.compile(r"^\s*(?:ERROR:\s*)?not found:", re.IGNORECASE | re.MULTILINE)


#: Message of an owned node id the targeted tier named that executed 0 times (deselected by a marker or
#: `-k` filter): unverified, never a pass. `retest_targeted` writes it; a node carrying it always blocks.
ZERO_RAN_MESSAGE = "unverified: ran 0 times (deselected or not collected)"
ZERO_RAN_RE = re.compile(r"^\s*(?:ERROR:\s*)?unverified: ran 0 times", re.IGNORECASE | re.MULTILINE)


def _detail(result: Mapping[str, Any]) -> dict:
    """`failing_detail` (a list of {node_id, message}) as {node_id: message}."""
    raw = result.get(FAILING_DETAIL_FIELD)
    out: dict = {}
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, Mapping) and item.get("node_id"):
                msg = item.get("message")
                out[str(item["node_id"])] = "" if msg is None else str(msg)
    return out


#: The tiers a land never gates on; equals `clean_overlay_verify.TIER_EXCLUDED` (pinned by a test, not
#: imported: that module is large and this one loads on every review op).
NON_GATING_MARKERS = ("cadence", "complete", "pending_fix", "designed_red")


def _is_non_gating_expr(node: ast.AST) -> bool:
    """True for `pytest.mark.<non-gating tier>` / `mark.<tier>`, bare or called, or a list/tuple holding one."""
    if isinstance(node, (ast.List, ast.Tuple)):
        return any(_is_non_gating_expr(e) for e in node.elts)
    if isinstance(node, ast.Call):
        node = node.func
    return isinstance(node, ast.Attribute) and node.attr in NON_GATING_MARKERS


@lru_cache(maxsize=256)
def _marked_scopes(path: str, mtime_ns: int) -> Tuple[bool, FrozenSet[str]]:
    """(module-level mark, names of functions/classes decorated with a non-gating tier) for one file.

    Keyed on mtime so an edited module is re-read; an unreadable or unparsable file is unmarked.
    """
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return False, frozenset()
    module_marked = False
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and node in tree.body:
            if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets):
                module_marked = module_marked or _is_non_gating_expr(node.value)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if any(_is_non_gating_expr(d) for d in node.decorator_list):
                names.add(node.name)
    return module_marked, frozenset(names)


def is_non_gating(node_id: str, root: Optional[str] = None) -> bool:
    """True when the node's module sets `pytestmark` to a non-gating tier (`NON_GATING_MARKERS`), or the
    node's function or an enclosing class carries the decorator. The file part resolves against `root`
    (default cwd). An unreadable or missing file is False (fail closed: it still blocks).
    """
    file_part, *scopes = node_id.split("::")
    path = Path(root or ".") / _norm_path(file_part)
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return False
    module_marked, names = _marked_scopes(str(path), mtime)
    if module_marked:
        return True
    return any(s.split("[", 1)[0] in names for s in scopes)


def is_designed_red(node_id: str, root: Optional[str] = None) -> bool:
    """Alias of `is_non_gating`, kept for existing callers."""
    return is_non_gating(node_id, root)


def non_gating_ids(ids, root: Optional[str] = None) -> List[str]:
    """The sorted, de-duplicated subset of `ids` that `is_non_gating` accepts."""
    if isinstance(ids, str):
        ids = [ids]
    return sorted({str(i) for i in ids or [] if is_non_gating(str(i), root)})


def from_reverify(result: Mapping[str, Any], root: Optional[str] = None) -> List[TestBlocker]:
    """Blockers for `failing` minus `pre_existing`, `sibling_owned`, `foreign_red` (a {node: paths}
    map; its keys), `kept`, `renamed_node` (ids a run-edited file no longer holds) and designed_red
    nodes (any `NON_GATING_MARKERS` tier), sorted by node id.

    Messages come from `failing_detail`; a node without detail has an empty message. A designed_red
    node is a worklist entry, never a gate (docs/reference/test-tiers.md); `root` locates its module.
    """
    ids = result.get("failing") or []
    if isinstance(ids, str):
        ids = [ids]
    excluded = (
        set(result.get("pre_existing") or [])
        | set(result.get("sibling_owned") or [])
        | set(result.get("foreign_red") or [])
        | set(result.get("kept") or [])
        | set(result.get("renamed_node") or [])
    )
    detail = _detail(result)
    return [
        TestBlocker(n, detail.get(n, ""))
        for n in sorted({str(i) for i in ids} - excluded)
        if not is_non_gating(n, root)
    ]


def _norm_path(p: str) -> str:
    p = str(p).replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def own_diff_blockers(
    result: Mapping[str, Any], own_paths, root: Optional[str] = None
) -> List[TestBlocker]:
    """`from_reverify` blockers whose node id's file part is in `own_paths`, or whose node id is in
    `passed_at_base` (green at base, red with the diff: the run's own, whatever its file).

    The file part is the text before the first `::`; both sides are normalised to `/`
    separators with a leading `./` stripped. `pre_existing` nodes are already excluded. A node in an
    own file whose message is pytest's "not found:" was renamed or removed by the run: it is no
    failure, and the file's other nodes still decide. A node whose message is `ZERO_RAN_MESSAGE` ran
    0 times: unverified, so it blocks whatever its file.
    """
    own = {_norm_path(p) for p in own_paths or []}
    base = {_norm_path(i) for i in result.get("passed_at_base") or []}
    out = []
    for b in from_reverify(result, root):
        if ZERO_RAN_RE.search(b.message):
            out.append(b)
            continue
        in_own = _norm_path(b.node_id.split("::", 1)[0]) in own
        if in_own and NOT_FOUND_RE.search(b.message):
            continue
        if in_own or _norm_path(b.node_id) in base:
            out.append(b)
    return out
