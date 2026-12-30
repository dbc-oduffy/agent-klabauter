"""Shard layout for record trees: which trees are month-sharded, where a new entry belongs, where one lives.

A month tree is `<tree>/<YYYY-MM>/<entry>` (entry: a file or a run folder). `LAYOUT` holds the shared
rows; a repo adds rows for its own folders in `REPO_LAYOUT_REL`. `coordinator/lib/output_tree_layout.py`
is the authoring twin with equal `LAYOUT` rows.

Negative-spec: stdlib only, no import-time work (on the Stop-hook path, like `record_homes`); no
subprocess; never creates a directory. `locate` costs one stat plus one REDIRECTS read, plus a listing
of the tree root only for a flat cite found in neither; the repo file is read once per root.
Paths in and out are repo-relative POSIX; `\\` input is accepted.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterator

SHARD_MONTH = "month"
SHARD_NONE = "none"
REDIRECTS_NAME = "REDIRECTS.md"
REPO_LAYOUT_REL = "state/output-tree-layout.json"
ROOT_EXEMPT_NAMES = (
    REDIRECTS_NAME, "INDEX.md", "OPEN-BATONS.md", ".gitkeep", ".gitignore", ".gitattributes", ".DS_Store",
)
ROOT_EXEMPT_PREFIXES = ("README",)

_ISO = r"(\d{4})-(\d{2})-\d{2}(?!\d)"
_DATE_PATTERNS = (
    re.compile(r"^" + _ISO),
    re.compile(r"^ask-(\d{4})(\d{2})\d{2}T\d{6}"),
    re.compile(r"^warp-" + _ISO),
    re.compile(r"(?<!\d)(\d{4})(\d{2})\d{2}T"),
    re.compile(r"(?<!\d)" + _ISO),
)
_MONTH_DIR = re.compile(r"^\d{4}-\d{2}$")


class LayoutCheckError(ValueError):
    """The layout cannot be verified (bad repo file or unreadable tree); enforcement must fail."""


def _rows(shard: str, reason: str, *trees_: str) -> tuple[tuple[str, str, str, str], ...]:
    return tuple((f"{t}/**", shard, "agent-klabauter", reason) for t in trees_)


def _state(*names: str) -> tuple[str, ...]:
    return tuple(f"state/{n}" for n in names)


# (tree_glob, disposition, owner, reason)
LAYOUT: tuple[tuple[str, str, str, str], ...] = (
    *_rows(
        SHARD_MONTH, "dated records",
        "docs/plans", "docs/delivery",
        *_state(
            "sizings", "handoffs", "audits", "run-evidence", "mise-inventory", "plan-blitz", "apm-rulings",
            "cross-repo-commitments", "completion-receipts", "delivery-verdicts", "spend",
            "superseding-reviews", "research", "reviews", "review-findings", "health", "post-run",
            "rulings", "backlogs", "problems", "recovery", "wave-maps",
        ),
    ),
    *_rows(SHARD_NONE, "live and parked run state", *_state("warp", "parked", "halt-resume-slots")),
    *_rows(
        SHARD_NONE, "open queue; closed rows leave the folder",
        *_state(
            "bug-backlog", "bug-queue", "debt-backlog", "improvement-queue", "lessons", "owed-legs",
            "backlog-pass", "pending-patches", "kr-suggestions",
        ),
    ),
    *_rows(
        SHARD_NONE, "looked up by digest, id or run",
        *_state("em-context", "pm-rulings", "pm-flags", "red-set", "review-claims", "symbol-knowledge"),
    ),
    *_rows(
        SHARD_NONE, "one long-lived record per id",
        *_state("goals", "initiatives", "roadmap", "workstreams", "strategic", "tasks"),
    ),
    *_rows(
        SHARD_NONE, "mailbox with its own layout",
        *_state("cross-repo", "cross-repo-declarations", "cross-repo-outbound", "memo-outbox", "memos"),
    ),
    *_rows(
        SHARD_NONE, "keyed by profile, session or run, or pinned by its writer",
        *_state("goal-blitz", "queue-grind", "records", "review-trail", "review-slices", "review-sidecars", "subagent-share"),
    ),
    *_rows(SHARD_NONE, "one file per month, written by distill", *_state("distillation-log")),
    *_rows(SHARD_NONE, "current weeks only; closed weeks move to the archive", *_state("week-changelog")),
    *_rows(
        SHARD_NONE, "fixed files at known names",
        *_state(
            "baselines", "bash-guards", "capabilities", "fact-contract-gate", "falsifiers",
            "generator-provenance", "measurements", "run-watermarks", "spawn-deletions", "stand-downs",
            "test-red", "test-tiers", "tests", "warm", "red-baseline-2026-07-20", "metrics", "peers", "emissions",
        ),
    ),
    *_rows(
        SHARD_NONE, "local or untracked output",
        *_state(
            "cache", "scratch", "test-runs", "live-engine-hand-edits", "stamp-merge-12c676", "coverage",
            "decision-record-reservations", "peer-notices", "ceremony", "dispatch-briefs", "plan-sidecars",
            "mise-workflows", "plan-trails", "block-discharge",
        ),
    ),
)

_REPO_CACHE: dict[str, tuple[tuple[tuple[str, str, str, str], ...], str | None]] = {}


def is_month_dir(name: str) -> bool:
    """True when `name` is a `YYYY-MM` shard directory name."""
    return _MONTH_DIR.match(name) is not None


def _date_month(name: str) -> str | None:
    for rx in _DATE_PATTERNS:
        for m in rx.finditer(name):
            if 1 <= int(m.group(2)) <= 12:
                return f"{m.group(1)}-{m.group(2)}"
    return None


def _norm(path: str) -> str:
    p = str(path).replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.strip("/")


def tree_of(glob: str) -> str:
    """`docs/plans/**` -> `docs/plans`."""
    return glob[:-3] if glob.endswith("/**") else glob


def _parse_repo_file(path: str) -> tuple[tuple[str, str, str, str], ...]:
    import json

    def bad(why: str) -> LayoutCheckError:
        return LayoutCheckError(f"{REPO_LAYOUT_REL} ({path}): {why}")

    try:
        with open(path, encoding="utf-8") as fh:
            data = json.loads(fh.read())
    except (FileNotFoundError, NotADirectoryError):
        return ()
    except (OSError, ValueError, RecursionError) as exc:
        raise bad(f"unreadable or malformed JSON: {exc}") from exc
    if not isinstance(data, dict) or set(data) != {"version", "rows"}:
        raise bad('expected exactly the keys "version" and "rows"')
    if type(data["version"]) is not int or data["version"] != 1 or not isinstance(data["rows"], list):
        raise bad('expected "version": 1 and a "rows" list')
    shared = {tree_of(row[0]) for row in LAYOUT}
    seen: set[str] = set()
    out: list[tuple[str, str, str, str]] = []
    for row in data["rows"]:
        if not isinstance(row, dict) or not set(row) <= {"tree", "shard", "reason"}:
            raise bad(f"a row holds only tree, shard and reason: {row!r}")
        tree, shard, reason = row.get("tree"), row.get("shard"), row.get("reason", "")
        if not isinstance(tree, str) or not isinstance(reason, str):
            raise bad(f"tree and reason must be strings: {row!r}")
        t = tree_of(_norm(tree))
        if tree.startswith(("/", "\\")) or ":" in t or any(s in ("", ".", "..") for s in t.split("/")):
            raise bad(f"tree must be a repo-relative folder: {tree!r}")
        if ".git" in t.lower().split("/") or any(s.startswith(t + "/") for s in shared):
            raise bad(f"tree may not be inside .git or hold a shared tree: {tree!r}")
        if t in seen:
            raise bad(f"two rows name {t}")
        if shard not in (SHARD_MONTH, SHARD_NONE):
            raise bad(f"{t}: unknown shard value {shard!r}")
        if shard == SHARD_NONE and not reason.strip():
            raise bad(f"{t}: a {SHARD_NONE!r} row needs a reason")
        seen.add(t)
        if t not in shared:  # the shared row wins, so a later shared row never breaks a repo that had its own
            out.append((f"{t}/**", shard, "repo", reason))
    return tuple(out)


def _repo_rows(repo_root: str | Path) -> tuple[tuple[str, str, str, str], ...]:
    key = os.path.abspath(str(repo_root))
    hit = _REPO_CACHE.get(key)
    if hit is None:
        try:
            hit = (_parse_repo_file(os.path.join(key, REPO_LAYOUT_REL)), None)
        except LayoutCheckError as exc:
            hit = ((), str(exc))
        _REPO_CACHE[key] = hit
    rows, error = hit
    if error is not None:
        raise LayoutCheckError(error)
    return rows


def _month_trees(rows: tuple[tuple[str, str, str, str], ...]) -> tuple[str, ...]:
    return tuple(tree_of(r[0]) for r in rows if r[1] == SHARD_MONTH)


def trees(repo_root: str | Path | None = None) -> tuple[str, ...]:
    """Month-sharded trees: the shared ones, plus the repo file's when `repo_root` is given."""
    shared = _month_trees(LAYOUT)
    if repo_root is None:
        return shared
    return shared + _month_trees(_repo_rows(repo_root))


def _tree_for(path: str, repo_root: str | Path | None) -> str | None:
    """The month tree holding `path`; a bad repo file falls back to the shared rows."""
    for tree in _month_trees(LAYOUT):
        if path.startswith(tree + "/"):
            return tree
    if not repo_root:
        return None
    try:
        rows = _repo_rows(repo_root)
    except LayoutCheckError:
        return None
    for tree in _month_trees(rows):
        if path.startswith(tree + "/"):
            return tree
    return None


def tree_disposition(tree: str, repo_root: str | Path | None = None) -> tuple[str, str]:
    """`(SHARD_MONTH | SHARD_NONE, reason)` for a declared tree; KeyError when no row declares it.

    Raises LayoutCheckError when the repo file is consulted and is bad.
    """
    t = tree_of(_norm(tree))
    for row in LAYOUT:
        if tree_of(row[0]) == t:
            return row[1], row[3]
    if repo_root is not None:
        for row in _repo_rows(repo_root):
            if tree_of(row[0]) == t:
                return row[1], row[3]
    raise KeyError(f"no LAYOUT row for tree {tree!r}")


def undeclared_trees(repo_root: str | Path) -> list[str]:
    """Sorted `state/*` directories with neither a shared nor a repo row. Dot-named dirs are skipped."""
    declared = {tree_of(row[0]) for row in LAYOUT + _repo_rows(repo_root)}
    try:
        with os.scandir(os.path.join(str(repo_root), "state")) as it:
            names = [e.name for e in it if e.is_dir() and not e.name.startswith(".") and e.name != "__pycache__"]
    except FileNotFoundError:
        return []
    return sorted(f"state/{n}" for n in names if f"state/{n}" not in declared)


def is_exempt(name: str) -> bool:
    """True for a name that legitimately sits at a tree root beside the shards."""
    return name in ROOT_EXEMPT_NAMES or name.startswith(ROOT_EXEMPT_PREFIXES)


def month_for(tree: str, filename: str, repo_root: str | Path | None = None) -> str | None:
    """`YYYY-MM` for an entry name under `tree` (a `<folder>/...` name is dated by the folder), or None.

    Raises KeyError for a tree that is not month-sharded.
    """
    t = tree_of(_norm(tree))
    if t not in _month_trees(LAYOUT) and _tree_for(t + "/", repo_root) != t:
        raise KeyError(f"no month LAYOUT row for tree {tree!r}")
    return _date_month(_norm(filename).partition("/")[0])


def _entry_name(tree: str, name: str) -> str:
    """`name` relative to `tree`, with a leading tree prefix and month shard dropped."""
    n = _norm(name)
    if n.startswith(tree + "/"):
        n = n[len(tree) + 1:]
    head, sep, tail = n.partition("/")
    return tail if sep and is_month_dir(head) else n


def flat_rel(path: str) -> str:
    """The flat spelling of a path in a shared month tree; any other path only normalized. Joins two
    cites of one record when either may carry the month folder."""
    p = _norm(path)
    tree = _tree_for(p, None)
    return f"{tree}/{_entry_name(tree, p)}" if tree else p


def shard_path(tree: str, name: str, repo_root: str | Path | None = None) -> str:
    """Repo-relative POSIX `<tree>/<YYYY-MM>/<name>` a new entry belongs at; `<folder>/<tail>` keeps both.

    Raises ValueError when the name carries no date.
    """
    t = tree_of(_norm(tree))
    entry = _entry_name(t, name)
    month = month_for(t, entry, repo_root)
    if month is None:
        raise ValueError(f"{entry!r} carries no date")
    return f"{t}/{month}/{entry}"


def write_rel(tree: str, name: str, today: object = None, repo_root: str | Path | None = None) -> str:
    """Where a writer puts `name`: its shard; else today's shard when `today` (`YYYY-MM-DD` or a date)
    is given; else the flat path.

    Never raises for an undated name; raises KeyError only for a tree that is not month-sharded.
    """
    t = tree_of(_norm(tree))
    entry = _entry_name(t, name)
    month = month_for(t, entry, repo_root)
    if month is None and today is not None:
        month = str(today)[:7]
    return f"{t}/{month}/{entry}" if month else f"{t}/{entry}"


_REDIRECT_ROWS: dict[str, tuple[tuple[int, int, int], dict[str, str]]] = {}


def _redirects(repo_root: str, tree: str) -> dict[str, str]:
    """The tree's REDIRECTS.md rows; read again only when the file changed. Callers must not change the dict."""
    path = os.path.join(os.path.abspath(repo_root), tree, REDIRECTS_NAME)
    try:
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        held = _REDIRECT_ROWS.get(path)
        if held is not None and held[0] == stamp:
            return held[1]
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return {}
    rows: dict[str, str] = {}
    for line in text.splitlines():
        if not line.lstrip().startswith("|"):
            continue
        cells = [c.strip().strip("`").strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 2:
            rows.setdefault(_norm(cells[0]), _norm(cells[1]))
    _REDIRECT_ROWS[path] = (stamp, rows)
    return rows


def _month_dirs(repo_root: str, tree: str) -> list[str]:
    try:
        with os.scandir(os.path.join(repo_root, tree)) as it:
            return sorted((e.name for e in it if _MONTH_DIR.match(e.name) and e.is_dir()), reverse=True)
    except OSError:
        return []


def locate(repo_root: str, rel: str) -> str:
    """Where the cited tree path (file or folder) lives now, repo-relative POSIX.

    The path itself if it exists; else the tree's REDIRECTS.md row for it or for its longest moved
    parent folder, tail re-appended; else the shard rule on the first segment under the tree. A flat
    cite not found there, or undated, is looked for in each month folder, newest first. A path under no month tree, or
    found nowhere and undated, returns normalized and unchanged; a missing sharded cite returns its
    flat twin when that exists.
    """
    p = _norm(rel)
    tree = _tree_for(p, repo_root)
    if tree is None or os.path.exists(os.path.join(repo_root, p)):
        return p
    redirects = _redirects(repo_root, tree)
    head, tail = p, ""
    while head != tree:
        if head in redirects:
            return redirects[head] + tail
        head, _, segment = head.rpartition("/")
        tail = f"/{segment}{tail}"
    rest = p[len(tree) + 1:]
    first, _, below = rest.partition("/")
    if _MONTH_DIR.match(first):
        if below and os.path.exists(os.path.join(repo_root, tree, below)):
            return f"{tree}/{below}"
        return p
    month = _date_month(first)
    by_rule = f"{tree}/{month}/{rest}" if month else p
    if month and os.path.exists(os.path.join(repo_root, by_rule)):
        return by_rule
    for shard in _month_dirs(repo_root, tree):
        if os.path.exists(os.path.join(repo_root, tree, shard, rest)):
            return f"{tree}/{shard}/{rest}"
    return by_rule


def resolve(path: str, repo_root: str | Path) -> str:
    """`locate` with the argument order of the lib twin."""
    return locate(str(repo_root), path)


def plan_sidecar_rel(repo_root: str, plan_rel: str, suffix: str) -> str:
    """The sidecar path beside wherever the cited plan lives now (`.md` swapped for `suffix`)."""
    p = locate(repo_root, plan_rel)
    return p[: -len(".md")] + suffix if p.endswith(".md") else p + suffix


def _tree_is_flat(repo_root: str, tree: str) -> bool:
    """True when the tree holds entries (files or folders) at its root and no `YYYY-MM` shard dir."""
    flat = False
    try:
        with os.scandir(os.path.join(repo_root, tree)) as it:
            for e in it:
                if e.is_dir():
                    if _MONTH_DIR.match(e.name):
                        return False
                    if not e.name.startswith(".") and e.name != "__pycache__":
                        flat = True
                elif not is_exempt(e.name):
                    flat = True
    except OSError:
        return False
    return flat


def layout_edge(repo_root: str, rel: str) -> str:
    """The path a cite of a written or not-yet-written entry takes in the layout the repo uses.

    An existing file wins in either layout (`locate`); otherwise a sharded cite in a tree that is
    flat (root entries, no shard dir) becomes its flat path. Anything else returns as `locate` does.
    """
    p = locate(repo_root, rel)
    if os.path.isfile(os.path.join(repo_root, p)):
        return p
    tree = _tree_for(p, repo_root)
    if tree is not None:
        month, _, name = p[len(tree) + 1:].partition("/")
        if name and "/" not in name and _MONTH_DIR.match(month) and _tree_is_flat(repo_root, tree):
            return f"{tree}/{name}"
    return p


def iter_entries(repo_root: str, tree: str, suffix: str) -> Iterator[str]:
    """Repo-relative POSIX paths of `suffix` files at the tree root, then in each `YYYY-MM` child dir.

    Root-exempt names (README*, INDEX.md, REDIRECTS.md, .gitkeep) are skipped. Order is unspecified.
    A missing tree yields nothing.
    """
    t = tree_of(_norm(tree))
    base = os.path.join(repo_root, t)
    shards: list[str] = []
    try:
        with os.scandir(base) as it:
            for e in it:
                if e.is_file():
                    if e.name.endswith(suffix) and not is_exempt(e.name):
                        yield f"{t}/{e.name}"
                elif _MONTH_DIR.match(e.name) and e.is_dir():
                    shards.append(e.name)
    except OSError:
        return
    for month in shards:
        try:
            with os.scandir(os.path.join(base, month)) as it:
                for e in it:
                    if e.is_file() and e.name.endswith(suffix) and not is_exempt(e.name):
                        yield f"{t}/{month}/{e.name}"
        except OSError:
            continue


def iter_tree_entries(repo_root: str | Path, tree: str, pattern: str) -> list[Path]:
    """Sorted files matching `pattern` at a month tree's root and in every `<YYYY-MM>/` shard.

    Exempt names are skipped; a missing tree returns []. Raises ValueError when `tree` is not a month tree.
    """
    t = tree_of(_norm(tree))
    if _tree_for(t + "/", repo_root) != t:
        raise ValueError(f"{tree!r} is not a month-sharded tree")
    base = Path(repo_root) / t
    if not base.is_dir():
        return []
    out: set[Path] = set()
    for d in [base, *(base / m for m in _month_dirs(str(repo_root), t))]:
        out.update(p for p in d.glob(pattern) if p.is_file() and not is_exempt(p.name))
    return sorted(out)


def iter_dir_entries(tree_dir: str | Path, suffix: str, *, strict: bool = False) -> list[Path]:
    """`suffix` files in `tree_dir` and in each of its `<YYYY-MM>/` shards, ordered by filename;
    the flat file comes before a shard's file of the same name.

    The directory form of `iter_entries`, for a caller already holding the tree's path. Exempt names
    are skipped. An unreadable or missing directory yields nothing; with `strict`, its OSError raises.
    """
    root = Path(tree_dir)
    found: list[Path] = []
    pending = [root]
    for folder in pending:
        try:
            with os.scandir(folder) as it:
                for e in it:
                    if e.is_file():
                        if e.name.endswith(suffix) and not is_exempt(e.name):
                            found.append(folder / e.name)
                    elif folder == root and _MONTH_DIR.match(e.name) and e.is_dir():
                        pending.append(folder / e.name)
        except OSError:
            if strict:
                raise
    return sorted(found, key=lambda p: (p.name, p.parent != root, p.parent.name))
