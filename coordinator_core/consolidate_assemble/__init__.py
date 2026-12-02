"""coordinator_core.consolidate_assemble — the `/consolidate-git` computed-
skill's read-only compute half.

Purpose: the dense mechanical spine `consolidate-git/SKILL.md` currently
hand-walks — current-identity resolution, branch enumeration + ownership
categorization (`git config user.email`, `git branch -a`,
`git log -1 --format=%ae`), worktree enumeration + reachability
categorization (`git worktree list --porcelain`, dirty check), unique-commit
computation (`git log cur..stale`), and inspection data-gather (one
header block per unique commit read from the same one `git log` that computes
the unique commits GLOBALLY, never one spawn per branch and never one per commit —
see `unique_commits_by_ref`) —
computed ONCE here rather than re-derived by the EM
reading raw git output on every invocation. Returns the eight-key decision
object (`artifact`/`preflight`/`gates`/`directives`/`judgment_points`/
`decisions`/`narration`/`next_move`) per the Tier-B contract; every mutating
step is either an unconditional `directives[]` entry (a branch with zero
unique commits is safe to delete outright — no judgment needed, EXCEPT a
backup ref, whose emptiness is its success condition; see
`is_backup_branch`) or gated
behind a `judgment_points[]` entry a human/EM disposition resolves
(absorb-or-skip on a branch WITH unique commits, dirty-worktree removal,
behind-main merge-first, and the Step 8 merge-ready recommendation).

`apply.py` (the mutating half) composes `coordinator_core.contract.apply_base`
directly — this module has no mutation opinion of its own; every directive
here names an existing atomic `cli` this package's own `apply.py` dispatch
table resolves.

Contract: coordinator-content-repo coordinator/docs/wiki/computed-skills.md
Spec backlink: coordinator-content-repo:pln-b4-baton-branch-lifecycle-comp-780d48, chunk C8

`brief()` routes every construction through the shipped
`coordinator_core.contract.decision_object.envelope.build_envelope` /
`.judgment.build_judgment_point`/`build_disposition` constructors — matching
`baton_assemble`'s and `orient-assemble brief`'s shape (Review: code-reviewer —
Finding 1; this module used to hand-assemble the 8-key envelope and each
`judgment_points[]` entry as a raw dict literal, bypassing `build_envelope`'s
own validation/defaults). Every emitted value (including each judgment
point's dict-shaped `evidence`) is unchanged from the prior hand-rolled
shape — a relocation through the canonical constructor, not a redesign.

Negative-spec:
    - Do NOT answer a judgment point: `recommend.py` derives a
      `recommendation` (or `evidence.missing_evidence`) from the commit
      evidence, and nothing reads it for control flow — `apply` acts only on
      supplied decisions. The `superseded` disposition resolves a
      `merge-ours` directive only when the operator supplied the superseding
      sha (`brief(superseded=...)`) and it is an ancestor of HEAD.
    - Every branch of any owner (`category: "others"` included), local and
      remote, is an absorb candidate: tip authorship never filters. Only the
      current branch, main and backup refs are report-only. Absorb is always a
      true merge (`merge-only`/`merge-and-delete`), never a cherry-pick. A
      `cloud-session` branch (see `CLOUD_SESSION_EMAIL`) is surfaced behind a
      judgment point only — never an unconditional delete, even at zero unique
      commits — unless its tip's `Operator:` trailer equals `my_email`, which
      makes it `mine-stale`.
    - Remotes: only `origin` is enumerated; a branch that exists solely on
      another remote is not seen. `refs/preserve/*` is never listed or touched.
    - The `skip` disposition resolves no delete directive: a delete that drops
      unabsorbed commits is not offered.
    - Do NOT re-introduce a per-commit OR per-branch `git show` — the
      inspection gather is one spawn total, across every stale branch's
      shas, not `unique_commits × ~100ms` or `stale_branches × ~100ms`
      (`coordinator_core/tests/test_no_unbatched_per_item_git_spawn.py`
      graduated this site off `_KNOWN_SITES`; a per-item or per-branch
      reintroduction fails that gate).
    - Do NOT shell out with a caller-derived string — every git invocation
      here is a literal argv list through the injected `run_git` callable,
      never a shell string built from a branch/path name.
    - Do NOT hand-roll a parallel 8-key envelope or judgment-point dict
      literal — route every construction through
      `decision_object.envelope.build_envelope` / `.judgment.
      build_judgment_point`/`build_disposition`, matching every sibling
      assembler in this baton.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Iterable, NamedTuple, Optional

from coordinator_core.contract.decision_object.envelope import build_envelope
from coordinator_core.contract.decision_object.judgment import (
    build_disposition,
    build_judgment_point,
)
from coordinator_core.consolidate_assemble import recommend as rec

RunGit = Callable[..., "subprocess.CompletedProcess[str]"]  # (args, cwd, input=None)

EXIT_OK = 0
EXIT_BUSINESS_FAILURE = 1
EXIT_USAGE = 2
EXIT_TRANSPORT_FAIL = 3

#: A stale branch whose tip is younger than this is never deleted by the brief's
#: directives: a delete cannot be declined at apply, so the floor lives where the
#: directive is emitted. Absorbing such a branch keeps it (`*-only` verbs).
RECENCY_FLOOR_SECONDS = 24 * 3600

#: Newest unique commits per branch that get a header block in `evidence.inspections`;
#: header cost is per commit, and a branch's full subject list is always in `evidence.commits`.
INSPECTED_COMMITS_PER_BRANCH = 10


def default_run_git(
    args: list[str], cwd: Path, input: Optional[str] = None
) -> "subprocess.CompletedProcess[str]":
    from coordinator_core.win_portability import no_console_creationflags

    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        input=input,
        capture_output=True,
        text=True,
        check=False,
        **no_console_creationflags(),
    )


def current_user_email(run_git: RunGit, repo_root: Path) -> str:
    proc = run_git(["config", "user.email"], repo_root)
    return proc.stdout.strip()


def current_branch(run_git: RunGit, repo_root: Path) -> str:
    proc = run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo_root)
    return proc.stdout.strip()


def resolve_main_branch(
    run_git: RunGit, repo_root: Path, rows: Optional[list[tuple[str, ...]]] = None
) -> Optional[str]:
    """`main`, else `master`; the `rev-parse` probe is skipped when `rows` (`ref_rows`) lists `refs/heads/main`."""
    if rows is not None and any(row[0] == "refs/heads/main" for row in rows):
        return "main"
    for candidate in ("main", "master"):
        proc = run_git(["rev-parse", "--verify", "--quiet", candidate], repo_root)
        if proc.returncode == 0:
            return candidate
    return None


def list_branches(run_git: RunGit, repo_root: Path) -> list[dict[str, Any]]:
    return list_branches_from(ref_rows(run_git, repo_root))


def list_branches_from(rows: list[tuple[str, ...]]) -> list[dict[str, Any]]:
    branches: dict[str, dict[str, Any]] = {}
    for refname, short, *_rest in rows:
        if refname.startswith("refs/heads/"):
            entry = branches.setdefault(short, {"name": short, "is_local": False, "is_remote": False})
            entry["is_local"] = True
        elif refname.startswith("refs/remotes/origin/"):
            if refname.rsplit("/", 1)[-1] == "HEAD":
                continue
            name = short.partition("/")[2]
            if not name:
                continue
            entry = branches.setdefault(name, {"name": name, "is_local": False, "is_remote": False})
            entry["is_remote"] = True
    out = []
    for name, entry in branches.items():
        ref = name if entry["is_local"] else f"origin/{name}"
        out.append({"name": name, "ref": ref, "is_local": entry["is_local"], "is_remote": entry["is_remote"]})
    return out


def tip_author(run_git: RunGit, repo_root: Path, ref: str) -> str:
    proc = run_git(["log", "-1", "--format=%ae", ref], repo_root)
    return proc.stdout.strip()


def ref_rows(run_git: RunGit, repo_root: Path) -> list[tuple[str, ...]]:
    proc = run_git(
        [
            "for-each-ref",
            "--format=%(refname)\t%(refname:short)\t%(authoremail:trim)"
            "\t%(trailers:key=Operator,valueonly,separator=%x2C)\t%(committerdate:unix)\t%(objectname)",
            "refs/heads",
            "refs/remotes",
        ],
        repo_root,
    )
    rows: list[tuple[str, ...]] = []
    for raw_line in proc.stdout.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        refname, short = parts[0], parts[1]
        if refname.startswith("refs/preserve/"):
            continue
        email = parts[2] if len(parts) > 2 else ""
        operator = parts[3].split(",", 1)[0].strip() if len(parts) > 3 else ""
        tip_time = parts[4].strip() if len(parts) > 4 else ""
        tip_sha = parts[5].strip() if len(parts) > 5 else ""
        rows.append((refname, short, email, operator, tip_time, tip_sha))
    return rows


def tip_authors(run_git: RunGit, repo_root: Path) -> dict[str, str]:
    return tip_authors_from(ref_rows(run_git, repo_root))


def tip_authors_from(rows: list[tuple[str, ...]]) -> dict[str, str]:
    return {row[1]: row[2] for row in rows}


def tip_operators_from(rows: list[tuple[str, ...]]) -> dict[str, str]:
    """`{ref: Operator trailer on the tip}` over already-fetched `ref_rows`;
    `""` when the tip carries none. The trailer is stamped by
    prepare-commit-msg from `coordinator.operator`, so a cloud-session tip
    (authored by `CLOUD_SESSION_EMAIL`) can still name its human."""
    return {row[1]: (row[3] if len(row) > 3 else "") for row in rows}


def tip_times_from(rows: list[tuple[str, ...]]) -> dict[str, int]:
    """`{ref: tip committer unix time}` over already-fetched `ref_rows`; a ref
    whose time is absent or unparseable is omitted (age unknown, no floor)."""
    times: dict[str, int] = {}
    for row in rows:
        if len(row) > 4 and row[4].isdigit():
            times[row[1]] = int(row[4])
    return times


def tip_shas_from(rows: list[tuple[str, ...]]) -> dict[str, str]:
    """`{ref: tip object sha}` over already-fetched `ref_rows`; a ref without one is omitted."""
    return {row[1]: row[5] for row in rows if len(row) > 5 and row[5]}


_BACKUP_BRANCH_SEGMENT_PREFIXES = ("backup", "pre-")


def is_backup_branch(name: str) -> bool:
    return any(
        segment.startswith(prefix)
        for segment in name.split("/")
        for prefix in _BACKUP_BRANCH_SEGMENT_PREFIXES
    )


CLOUD_SESSION_EMAIL = "noreply@anthropic.com"


def categorize_branch(
    name: str, current: str, main_branch: Optional[str], tip_email: str, my_email: str, tip_operator: str = ""
) -> str:
    if name == current:
        return "current"
    if main_branch is not None and name == main_branch:
        return "main"
    if is_backup_branch(name):
        return "backup"
    if tip_email == my_email:
        return "mine-stale"
    if tip_email == CLOUD_SESSION_EMAIL and tip_operator and tip_operator == my_email:
        return "mine-stale"
    if tip_email == CLOUD_SESSION_EMAIL:
        return "cloud-session"
    return "others"


def list_worktrees(run_git: RunGit, repo_root: Path) -> list[dict[str, Any]]:
    proc = run_git(["worktree", "list", "--porcelain"], repo_root)
    worktrees: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for raw_line in proc.stdout.splitlines():
        line = raw_line.rstrip("\n")
        if not line:
            if current:
                worktrees.append(current)
                current = {}
            continue
        if line.startswith("worktree "):
            current = {"path": line[len("worktree "):], "branch": None, "head": None, "locked": False}
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD "):]
        elif line.startswith("branch "):
            ref = line[len("branch "):]
            current["branch"] = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
        elif line.startswith("locked"):
            current["locked"] = True
    if current:
        worktrees.append(current)
    return worktrees


def worktree_is_dirty(run_git: RunGit, worktree_path: str) -> dict[str, Any]:
    try:
        proc = run_git(["--no-optional-locks", "status", "--porcelain"], Path(worktree_path))
    except (FileNotFoundError, NotADirectoryError):
        if Path(worktree_path).is_dir():
            raise
        return {
            "degraded": True,
            "prunable": True,
            "evidence": f"{worktree_path} registered but missing on disk (prunable/stale worktree)",
        }
    if proc.returncode != 0:
        return {
            "degraded": True,
            "evidence": (
                f"worktree dirty-tree probe: git status --porcelain exited "
                f"{proc.returncode} for {worktree_path!r} "
                f"(stderr: {proc.stderr.strip()!r}) — cannot tell dirty from clean."
            ),
        }
    return {"degraded": False, "value": bool(proc.stdout.strip())}


def branch_reachable(run_git: RunGit, repo_root: Path, ref: str, target: str) -> bool:
    proc = run_git(["merge-base", "--is-ancestor", ref, target], repo_root)
    return proc.returncode == 0


def _ancestors_of_head(run_git: RunGit, repo_root: Path, shas: Iterable[str]) -> set[str]:
    """The subset of `shas` that resolve to a commit already reachable from HEAD.
    Two spawns whatever len(shas): one `cat-file --batch-check` resolve, one
    `rev-list --stdin` with `^HEAD` first. A blank, `-`-led, unknown or
    non-commit entry is never an ancestor. Both probes feed stdin, which
    `run_git` must accept as an `input=` keyword."""
    wanted = sorted({s for s in shas if s and not s.startswith("-") and "\n" not in s})
    if not wanted:
        return set()
    resolve = run_git(
        ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
        repo_root,
        input="".join(f"{s}^{{commit}}\n" for s in wanted),
    )
    if resolve.returncode != 0:
        return set()
    rows = resolve.stdout.splitlines()
    if len(rows) != len(wanted):
        return set()
    oid_of = {s: row.split(" ", 1)[0] for s, row in zip(wanted, rows) if not row.endswith(" missing")}
    if not oid_of:
        return set()
    walk = run_git(
        ["rev-list", "--stdin"],
        repo_root,
        input="^HEAD\n" + "".join(f"{oid}\n" for oid in sorted(set(oid_of.values()))),
    )
    if walk.returncode != 0:
        return set()
    unmerged = set(walk.stdout.split())
    return {s for s, oid in oid_of.items() if oid not in unmerged}


def branches_merged_into(run_git: RunGit, repo_root: Path, target: str) -> set[str]:
    proc = run_git(["branch", "--merged", target], repo_root)
    names: set[str] = set()
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip().lstrip("* ").strip()
        if not line or "->" in line:
            continue
        names.add(line)
    return names


class _RefWalk(NamedTuple):
    """One ref's slice of the union walk: commit lines, reachable shas, tip sha and tree."""

    lines: list[str]
    reachable: frozenset[str]
    tip: str
    tree: str


def _walk_refs(
    run_git: RunGit,
    repo_root: Path,
    base: str | list[str],
    refs: list[str],
    tip_shas: Optional[dict[str, str]] = None,
) -> dict[str, _RefWalk]:
    """One `git log` over all `refs` excluding every `base`, walked per ref by parent links.

    The union is closed under "reachable from a tip and not from any base", so each ref's
    walk equals `base..ref`. A ref with no unique commit carries an empty walk.
    Rows without a `%T` field (3-field) leave the tree "". `tip_shas` (ref -> commit sha, from
    `ref_rows`) replaces the tip `rev-parse` spawn when it covers every ref.
    """
    if not refs:
        return {}
    sep = "\x1f"
    bases = [base] if isinstance(base, str) else base
    proc = run_git(
        ["log", f"--format=%H{sep}%P{sep}%T{sep}%h %s", *refs, *[f"^{b}" for b in bases]], repo_root
    )
    rows: dict[str, tuple[list[str], str, str]] = {}
    order: list[str] = []
    for line in proc.stdout.splitlines():
        parts = line.split(sep, 3)
        if len(parts) == 4:
            sha, parents, tree, subject = parts
        elif len(parts) == 3:
            sha, parents, subject = parts
            tree = ""
        else:
            continue
        rows[sha] = (parents.split(), subject, tree)
        order.append(sha)

    if tip_shas is not None and all(r in tip_shas for r in refs):
        tips = [tip_shas[r] for r in refs]
    else:
        tips_proc = run_git(["rev-parse", *[f"{r}^{{commit}}" for r in refs]], repo_root)
        tips = tips_proc.stdout.split()
    out: dict[str, _RefWalk] = {}
    for ref, tip in zip(refs, tips):
        seen: set[str] = set()
        stack = [tip] if tip in rows else []
        while stack:
            sha = stack.pop()
            if sha in seen or sha not in rows:
                continue
            seen.add(sha)
            stack.extend(rows[sha][0])
        out[ref] = _RefWalk(
            [rows[sha][1] for sha in order if sha in seen],
            frozenset(seen),
            tip,
            rows[tip][2] if tip in rows else "",
        )
    return out


def unique_commits_by_ref(
    run_git: RunGit, repo_root: Path, base: str, refs: list[str]
) -> dict[str, list[str]]:
    """Per-ref `<abbrev> <subject>` lines of `base..ref`, one `git log` for all refs.

    Order within a ref follows the union walk.
    """
    return {ref: walk.lines for ref, walk in _walk_refs(run_git, repo_root, base, refs).items()}


RELATIONS_CAP = 50


def branch_relations(walks: dict[str, _RefWalk]) -> list[dict[str, str]]:
    """Pairwise `ancestor-of` / `same-tree-as` rows over refs that have unique commits.

    A is `ancestor-of` B when A's tip is in B's reachable set and the tips differ.
    Equal tips, or equal non-empty tip trees, give one `same-tree-as` row per pair.
    """
    live = sorted(ref for ref, w in walks.items() if w.lines)
    rels: list[dict[str, str]] = []
    for i, a in enumerate(live):
        wa = walks[a]
        for b in live[i + 1 :]:
            wb = walks[b]
            if wa.tip == wb.tip or (wa.tree and wa.tree == wb.tree):
                rels.append({"relation": "same-tree-as", "branch": a, "other": b})
        for b in live:
            if b != a and wa.tip != walks[b].tip and wa.tip in walks[b].reachable:
                rels.append({"relation": "ancestor-of", "branch": a, "other": b})
    return rels


def inspect_commits(
    run_git: RunGit, repo_root: Path, shas: list[str]
) -> tuple[dict[str, str], dict[str, list[rec.Change]]]:
    """`({sha: git log header block}, {sha: raw tree-diff rows})` from one stdin-fed
    `git log --no-walk=unsorted --raw --no-abbrev --no-renames --stdin`. The rows are kept out of
    the blocks; a merge commit has none."""
    if not shas:
        return {}, {}
    stdout = run_git(
        ["log", "--no-walk=unsorted", "--raw", "--no-abbrev", "--no-renames", "--stdin"],
        repo_root,
        input="".join(f"{s}\n" for s in shas),
    ).stdout

    blocks: dict[str, str] = {}
    changes: dict[str, list[rec.Change]] = {}
    pending: Optional[str] = None
    lines: list[str] = []
    remaining = list(shas)
    for line in stdout.splitlines(keepends=True):
        if remaining and line.startswith("commit ") and line[len("commit "):].startswith(remaining[0]):
            if pending is not None:
                blocks[pending], changes[pending] = _split_raw_rows(lines)
            pending = remaining.pop(0)
            lines = [line]
            continue
        if pending is not None:
            lines.append(line)
    if pending is not None:
        blocks[pending], changes[pending] = _split_raw_rows(lines)
    return blocks, changes


def _split_raw_rows(lines: list[str]) -> tuple[str, list[rec.Change]]:
    """A commit's block without its ":" rows (and the blank line before them), plus the parsed rows."""
    parsed = [c for c in map(rec.parse_raw_row, lines) if c is not None]
    first = next((i for i, ln in enumerate(lines) if ln.startswith(":")), None)
    if first is not None:
        lines = [
            ln for i, ln in enumerate(lines) if not ln.startswith(":") and not (i == first - 1 and not ln.strip())
        ]
    return _drop_batch_separator("".join(lines)), parsed


def _drop_batch_separator(block: str) -> str:
    return block[:-1] if block.endswith("\n\n") else block


#: Characters of joined pathspecs one `diff-tree` may carry; a Windows command line holds 32767.
PATHSPEC_ARG_BUDGET = 24000


def admit_for_comparison(paths_by_tip: dict[str, list[str]]) -> list[str]:
    """Tips, fewest paths first, whose union of paths stays within `PATHSPEC_ARG_BUDGET` characters."""
    admitted: list[str] = []
    union: dict[str, None] = {}
    size = 0
    for tip in sorted(paths_by_tip, key=lambda t: len(paths_by_tip[t])):
        added = [p for p in paths_by_tip[tip] if p not in union]
        cost = sum(len(p) + 1 for p in added)
        if size + cost > PATHSPEC_ARG_BUDGET:
            break
        union.update(dict.fromkeys(added))
        size += cost
        admitted.append(tip)
    return admitted


def compare_tips_with_head(
    run_git: RunGit, repo_root: Path, head: str, paths_by_tip: dict[str, list[str]]
) -> dict[str, Optional[dict[str, tuple[str, str]]]]:
    """`{tip: {path: (HEAD blob, tip blob)}}` for each tip's differing paths, from ONE stdin-fed
    `git diff-tree`; `rec.ZERO` is an absent path, a path with no row is identical on both sides.
    A failed call or a tip with no header maps to None. Never runs without pathspecs: unlimited it
    walks the whole tree."""
    if not paths_by_tip:
        return {}
    union = list(dict.fromkeys(p for paths in paths_by_tip.values() for p in paths))
    proc = run_git(
        [
            "--literal-pathspecs", "diff-tree", "--stdin", "-r", "--raw", "--no-abbrev", "--no-renames",
            "--always", "--", *union,
        ],
        repo_root,
        input="".join(f"{tip} {head}\n" for tip in paths_by_tip),
    )
    if proc.returncode != 0:
        return {tip: None for tip in paths_by_tip}
    sections: dict[str, dict[str, tuple[str, str]]] = {}
    current: Optional[dict[str, tuple[str, str]]] = None
    for line in proc.stdout.splitlines():
        change = rec.parse_raw_row(line)
        if change is not None:
            if current is not None and change.readable:
                current[change.path] = (change.pre, change.post)
        elif line.strip():
            current = sections.setdefault(line.strip(), {})
    return {
        tip: ({p: row for p, row in sections[tip].items() if p in wanted} if tip in sections else None)
        for tip, wanted in ((t, set(paths)) for t, paths in paths_by_tip.items())
    }


_ABSORB_CLIS = ("merge-only", "merge-and-delete", "merge-ours")


def _test_gate_entry(
    directives: list[dict[str, Any]],
    worktree_entries: list[dict[str, Any]],
    repo_root: Path,
    run_git: RunGit,
) -> Optional[dict[str, Any]]:
    """The terminal gate between the absorbs and /merge-to-main, or None when
    nothing is absorbed. It lives in `gates`, not `directives[]`: the EM runs it
    and apply never spawns pytest, so no apply handler may exist for it. The
    pre-absorb HEAD comes from the worktree listing already read; a rev-parse
    is spent only when that listing lacks the primary worktree."""
    depends_on = [d["id"] for d in directives if d.get("cli") in _ABSORB_CLIS]
    if not depends_on:
        return None
    root = repo_root.resolve()
    pre_head = next((w.get("head") for w in worktree_entries if Path(w["path"]).resolve() == root), None)
    if not pre_head:
        pre_head = run_git(["rev-parse", "HEAD"], repo_root).stdout.strip() or "HEAD"
    return {
        "id": "d-test-gate",
        "depends_on": depends_on,
        "pre_absorb_head": pre_head,
        "changed_files_command": ["git", "diff", "--name-only", f"{pre_head}..HEAD"],
        "test_command": "pytest <the test files covering changed_files>",
        "scope": "targeted tests only, never a broad suite; red blocks /merge-to-main",
    }


EVIDENCE_COMMIT_CAP = 10
EVIDENCE_STAT_FILE_CAP = 15


def _cap_stat(block: str) -> str:
    """Keep a `git show --stat` block's header, its first `EVIDENCE_STAT_FILE_CAP`
    per-file lines and its summary line; a dropped middle is named, not silent."""
    lines = block.splitlines(keepends=True)
    file_idx = [i for i, ln in enumerate(lines) if " | " in ln]
    if len(file_idx) <= EVIDENCE_STAT_FILE_CAP:
        return block
    drop = set(file_idx[EVIDENCE_STAT_FILE_CAP:])
    kept = [ln for i, ln in enumerate(lines) if i not in drop]
    at = file_idx[EVIDENCE_STAT_FILE_CAP]
    marker = f" ... {len(drop)} more file(s) omitted (--full-evidence)\n"
    return "".join(kept[:at] + [marker] + kept[at:])


def brief(
    repo_root: Optional[Path] = None,
    my_email: Optional[str] = None,
    run_git: Optional[RunGit] = None,
    now: Optional[float] = None,
    superseded: Optional[dict[str, str]] = None,
    full_evidence: bool = False,
    summary: bool = False,
) -> dict[str, Any]:
    """`full_evidence` lifts the per-branch cap of `EVIDENCE_COMMIT_CAP` commit
    lines (and their `git show --stat` inspections); default evidence carries
    `commit_count` and, when truncated, `omitted`.

    `summary` trims the envelope to counts and judgment-point ids — the compact
    shape a chat-context-constrained host (Vibe) reads instead of the full
    `gates.branches` evidence blocks.

    `superseded` maps branch name to the operator-supplied superseding sha;
    each accepted entry yields a `merge-ours` directive behind the branch's
    `superseded` disposition. A sha that is not an ancestor of HEAD is refused
    (listed in `gates.superseded_refused`, no directive)."""
    run_git = run_git or default_run_git
    superseded = superseded or {}
    superseded_refused: list[dict[str, str]] = []
    now = time.time() if now is None else now
    repo_root = repo_root or Path.cwd()

    my_email = my_email or current_user_email(run_git, repo_root)
    current = current_branch(run_git, repo_root)
    ref_listing = ref_rows(run_git, repo_root)
    main_branch = resolve_main_branch(run_git, repo_root, ref_listing)
    all_tip_authors = tip_authors_from(ref_listing)
    all_tip_operators = tip_operators_from(ref_listing)
    all_tip_times = tip_times_from(ref_listing)
    branch_entries = list_branches_from(ref_listing)
    branches_report: list[dict[str, Any]] = []
    directives: list[dict[str, Any]] = []
    judgment_points: list[dict[str, Any]] = []

    stale_branches: list[dict[str, Any]] = []

    for entry in branch_entries:
        name, ref = entry["name"], entry["ref"]
        if name == current or (main_branch is not None and name == main_branch):
            branches_report.append({**entry, "category": "current" if name == current else "main"})
            continue

        author = all_tip_authors[ref] if ref in all_tip_authors else tip_author(run_git, repo_root, ref)
        operator = all_tip_operators.get(ref, "")
        category = categorize_branch(name, current, main_branch, author, my_email, operator)
        if category not in ("mine-stale", "cloud-session", "others"):
            branches_report.append({**entry, "tip_author": author, "operator": operator, "category": category})
            continue

        recent = ref in all_tip_times and now - all_tip_times[ref] < RECENCY_FLOOR_SECONDS
        report_row = {
            **entry,
            "tip_author": author,
            "operator": operator,
            "category": category,
            **({"recent": True} if recent else {}),
        }
        branches_report.append(report_row)
        stale_branches.append(
            {"entry": entry, "name": name, "category": category, "recent": recent, "report_row": report_row}
        )

    # Excludes both: HEAD so an already-absorbed tip counts zero, main so a `current`
    # behind main does not report main-only commits as unique.
    walks = _walk_refs(
        run_git, repo_root, list(dict.fromkeys([current, *([main_branch] if main_branch else [])])),
        [s["entry"]["ref"] for s in stale_branches],
        tip_shas_from(ref_listing),
    )
    commits_by_ref = {ref: w.lines for ref, w in walks.items()}
    ref_to_name = {s["entry"]["ref"]: s["name"] for s in stale_branches}
    relations = [
        {**r, "branch": ref_to_name[r["branch"]], "other": ref_to_name[r["other"]]}
        for r in branch_relations(walks)
    ]
    covered_by: dict[str, list[str]] = {}
    for r in relations:
        covered_by.setdefault(r["branch"], []).append(r["other"])
        if r["relation"] == "same-tree-as":
            covered_by.setdefault(r["other"], []).append(r["branch"])
    for stale in stale_branches:
        commits = commits_by_ref.get(stale["entry"]["ref"], [])
        stale["commits"] = commits
        stale["commit_count"] = len(commits)
        shown = commits if full_evidence else commits[:EVIDENCE_COMMIT_CAP]
        stale["shown"] = shown
        stale["shas"] = [line.split(" ", 1)[0] for line in shown]
        stale["report_row"]["unique_commit_count"] = len(commits)
        stale["inspected_shas"] = stale["shas"] if full_evidence else stale["shas"][:INSPECTED_COMMITS_PER_BRANCH]

    global_stats, global_changes = inspect_commits(
        run_git, repo_root, list(dict.fromkeys(sha for s in stale_branches for sha in s["inspected_shas"]))
    )
    if not full_evidence:
        global_stats = {sha: _cap_stat(block) for sha, block in global_stats.items()}

    for stale in stale_branches:
        tip = walks[stale["entry"]["ref"]].tip if stale["entry"]["ref"] in walks else ""
        inspected_lines = stale["shown"][: len(stale["inspected_shas"])]
        stale["inspected"] = [
            (line.split(" ", 1)[0], line.partition(" ")[2], global_changes.get(line.split(" ", 1)[0]))
            for line in inspected_lines
        ]
        stale["tip"] = tip
        stale["changed_paths"] = rec.changed_paths(stale["inspected"])
    head_sha = tip_shas_from(ref_listing).get(current, "")
    paths_by_tip: dict[str, list[str]] = {}
    for stale in stale_branches:
        changed = stale["changed_paths"]
        readable = [
            c.path for _sha, _subject, changes in stale["inspected"] for c in changes or () if c.readable
        ]
        stale["compare_paths"] = list(dict.fromkeys(readable)) if len(changed) <= rec.COMPARE_PATH_CAP else []
        if stale["tip"] and stale["compare_paths"]:
            known = paths_by_tip.get(stale["tip"], [])
            paths_by_tip[stale["tip"]] = list(dict.fromkeys([*known, *stale["compare_paths"]]))
    admitted = admit_for_comparison(paths_by_tip)
    if admitted and not head_sha:
        head_sha = run_git(["rev-parse", "HEAD"], repo_root).stdout.strip()
    tip_diffs = (
        compare_tips_with_head(run_git, repo_root, head_sha, {t: paths_by_tip[t] for t in admitted})
        if admitted and head_sha
        else {}
    )
    for stale in stale_branches:
        stale["tip_diff"] = tip_diffs.get(stale["tip"]) if stale["tip"] in tip_diffs else None
        stale["past_budget"] = bool(stale["compare_paths"]) and stale["tip"] not in admitted

    superseding_ancestors = _ancestors_of_head(
        run_git, repo_root, [superseded[s["name"]] for s in stale_branches if s["name"] in superseded]
    )

    for stale in stale_branches:
        entry, name, commits, shas = stale["entry"], stale["name"], stale["commits"], stale["shas"]
        ref = entry["ref"]

        delete_directive_id = f"d-delete-{name}"  # zero-commit branches only
        recent = stale["recent"]
        if not commits:
            is_cloud = stale["category"] == "cloud-session"
            # A cloud-session or recent-tip branch is deleted only on a judged disposition.
            needs_judgment = is_cloud or recent
            delete_jp_id = f"j-delete-{name}"
            directives.append(
                {
                    "id": delete_directive_id,
                    "cli": "delete-only",
                    "args": [name]
                    + (["origin"] if entry["is_remote"] else [])
                    + (["judged-recent"] if recent and entry["is_remote"] else []),
                    "depends_on": delete_jp_id if needs_judgment else None,
                    "already_satisfied": False,
                }
            )
            if needs_judgment:
                tip_time = all_tip_times.get(ref)
                delete_outcome = rec.recommend_delete(name, recent, None if tip_time is None else now - tip_time)
                judgment_points.append(
                    build_judgment_point(
                        **rec.settle(delete_outcome, {"commit_count": 0, "commits": [], "inspections": []}),
                        id=delete_jp_id,
                        question=(
                            f"{'Cloud-session branch' if is_cloud else 'Branch'} {name!r} has no unique commits"
                            + (" and a recent tip" if recent else "")
                            + " — delete or keep?"
                        ),
                        dispositions=[
                            build_disposition("delete", resolves=[delete_directive_id]),
                            build_disposition("keep"),
                        ],
                        revalidate_at_dispatch=False,
                    )
                )
            continue

        inspections = [{"sha": sha, "stat": global_stats.get(sha, "")} for sha in stale["inspected_shas"]]
        jp_id = f"j-absorb-{name}"
        covered = list(dict.fromkeys(covered_by.get(name, [])))
        absorb_directive_id = f"d-absorb-{name}"
        absorb_cli = "merge-only" if recent else "merge-and-delete"
        directives.append(
            {
                "id": absorb_directive_id,
                "cli": absorb_cli,
                "args": [name, ref] + ([] if recent or not entry["is_remote"] else ["origin"]),
                "depends_on": jp_id,
                "already_satisfied": False,
            }
        )
        supersede_directive_id = f"d-supersede-{name}"
        supersede_sha = superseded.get(name)
        supersede_resolves: list[str] = []
        supersede_guidance = f"re-run brief with --superseded {name}=<superseding-sha> to emit the merge-ours"
        if supersede_sha is not None:
            if supersede_sha not in superseding_ancestors:
                superseded_refused.append(
                    {"branch": name, "sha": supersede_sha, "reason": "superseding sha is not an ancestor of HEAD"}
                )
                supersede_guidance = f"superseding sha {supersede_sha!r} is not an ancestor of HEAD; refused"
            else:
                directives.append(
                    {
                        "id": supersede_directive_id,
                        "cli": "merge-ours",
                        "args": [name, ref, supersede_sha],
                        "depends_on": jp_id,
                        "already_satisfied": False,
                    }
                )
                supersede_resolves = [supersede_directive_id]
                supersede_guidance = f"merge -s ours naming {supersede_sha}; the branch is kept"
        paths = stale["changed_paths"]
        path_cap = len(paths) if full_evidence else EVIDENCE_STAT_FILE_CAP
        absorb_outcome = rec.recommend_absorb(
            rec.AbsorbFacts(
                ref=ref,
                unique_count=stale["commit_count"],
                inspected=stale["inspected"],
                diff=stale["tip_diff"],
                superseded_sha=supersede_sha if supersede_resolves else None,
                covered_by=covered,
                paths_over_cap=len(paths) if len(paths) > rec.COMPARE_PATH_CAP else 0,
                paths_past_budget=len(paths) if stale["past_budget"] else 0,
            )
        )
        absorb_evidence = {
            "commit_count": stale["commit_count"],
            "commits": stale["shown"],
            "inspections": inspections,
            **({"covered_by": covered} if covered else {}),
            **({"omitted": stale["commit_count"] - len(stale["shown"])} if len(stale["shown"]) < stale["commit_count"] else {}),
            **({"changed_paths": paths[:path_cap]} if paths else {}),
            **({"changed_paths_omitted": len(paths) - path_cap} if len(paths) > path_cap else {}),
        }
        judgment_points.append(
            build_judgment_point(
                **rec.settle(absorb_outcome, absorb_evidence),
                id=jp_id,
                question=(
                    f"Branch {name!r} has {len(commits)} unique commit(s) — absorb, supersede or skip?"
                    + (" (tip is recent: absorb keeps the branch)" if recent else "")
                    + (f" Covered by {', '.join(covered)}." if covered else "")
                ),
                dispositions=[
                    build_disposition("absorb", resolves=[absorb_directive_id]),
                    build_disposition("superseded", resolves=supersede_resolves, guidance=supersede_guidance),
                    build_disposition("skip", resolves=[]),
                ],
                revalidate_at_dispatch=False,
            )
        )

    worktree_entries = list_worktrees(run_git, repo_root)
    worktrees_report: list[dict[str, Any]] = []
    branch_names_set = {b["name"] for b in branch_entries}
    merged_into_target = branches_merged_into(run_git, repo_root, main_branch or current)
    for wt in worktree_entries:
        branch_name = wt.get("branch")
        wt_path = wt["path"]
        if Path(wt_path).resolve() == repo_root.resolve() or branch_name is None:
            worktrees_report.append({**wt, "category": "primary-or-detached"})
            continue
        if branch_name == current:
            worktrees_report.append({**wt, "category": "current"})
            continue

        author = (
            all_tip_authors[branch_name]
            if branch_name in branch_names_set and branch_name in all_tip_authors
            else tip_author(run_git, repo_root, branch_name if branch_name in branch_names_set else wt_path)
        )
        reachable = branch_name in merged_into_target
        if reachable:
            dirty_probe = worktree_is_dirty(run_git, wt_path)
        elif Path(wt_path).is_dir():
            dirty_probe = {"degraded": False, "unprobed": True}  # unique work is never removed
        else:
            dirty_probe = {"degraded": True, "prunable": True, "unprobed": True}
        prunable = dirty_probe.get("prunable", False)
        if dirty_probe.get("unprobed") and not prunable:
            dirty = None
        else:
            dirty = (dirty_probe["degraded"] and not prunable) or dirty_probe.get("value", False)
        category = "stale-absorbed" if reachable else "stale-unique-work"
        worktrees_report.append(
            {
                **wt,
                "tip_author": author,
                "category": category,
                "dirty": dirty,
                "dirty_probe_degraded": dirty_probe["degraded"],
                "prunable": prunable,
            }
        )

        if not reachable:
            continue

        remove_directive_id = f"d-worktree-remove-{wt_path}"
        if dirty:
            jp_id = f"j-worktree-dirty-{wt_path}"
            if dirty_probe["degraded"]:
                question = (
                    f"Worktree {wt_path!r}'s dirty-tree probe failed "
                    f"({dirty_probe['evidence']}) — cannot confirm clean, remove anyway?"
                )
            else:
                question = f"Worktree {wt_path!r} has uncommitted changes — remove anyway?"
            worktree_outcome = rec.recommend_worktree(
                wt_path, dirty_probe["degraded"], dirty_probe.get("evidence", "")
            )
            judgment_points.append(
                build_judgment_point(
                    **rec.settle(
                        worktree_outcome,
                        {"path": wt_path, "branch": branch_name, "probe_degraded": dirty_probe["degraded"]},
                    ),
                    id=jp_id,
                    question=question,
                    dispositions=[
                        build_disposition("proceed", resolves=[remove_directive_id]),
                        build_disposition("preserve"),
                    ],
                    revalidate_at_dispatch=False,
                )
            )
            depends_on = jp_id
        else:
            depends_on = None
        directives.append(
            {
                "id": remove_directive_id,
                "cli": "worktree-remove",
                "args": [wt_path],
                "depends_on": depends_on,
                "already_satisfied": False,
            }
        )

    # C6 fix (docs/plans/2026-08-19-directives-name-an-op-not-a-cli.md § C6,
    # BREAK-CLASS): reads whichever key the directive actually carries
    # (`op` or `cli`) rather than unguardedly subscripting `d["cli"]`. Every
    # directive `_build_directives` emits today still carries `cli` (none of
    # consolidate's six verbs migrate — see `apply.py`'s own discriminator
    # comment above its `_CLI_DISPATCH`), so this is a latent-bug fix, not a
    # behavior change: the moment any consolidate verb carried `op` instead,
    # this would have raised `KeyError` here, before `apply()` and before
    # pre-validation.
    if any(d.get("op", d.get("cli")) == "worktree-remove" for d in directives):
        directives.append(
            {"id": "d-worktree-prune", "cli": "worktree-prune", "args": [], "depends_on": None, "already_satisfied": False}
        )
    if directives:
        directives.insert(
            0, {"id": "d-fetch-prune", "cli": "fetch-prune", "args": [], "depends_on": None, "already_satisfied": False}
        )

    test_gate = _test_gate_entry(directives, worktree_entries, repo_root, run_git)

    behind_main = None
    if main_branch is not None and current != main_branch:
        behind_main = not branch_reachable(run_git, repo_root, main_branch, current)
        if behind_main:
            behind_evidence = {"current": current, "main_branch": main_branch}
            judgment_points.append(
                build_judgment_point(
                    **rec.settle(rec.recommend_behind_main(current, main_branch), behind_evidence),
                    id="j-behind-main",
                    question=f"{current!r} is behind {main_branch!r} — merge main in before absorbing?",
                    dispositions=[
                        build_disposition("merge-main-first"),
                        build_disposition("proceed-anyway"),
                    ],
                    revalidate_at_dispatch=False,
                    reportable=False,
                )
            )

    if directives or judgment_points:
        ready_outcome = rec.recommend_merge_ready(len(directives), len(judgment_points), test_gate is not None)
        judgment_points.append(
            build_judgment_point(
                **rec.settle(ready_outcome, {"branches": branches_report, "worktrees": worktrees_report}),
                id="j-merge-ready",
                question="Consolidation looks complete — chain into /merge-to-main?",
                dispositions=[
                    build_disposition("chain-to-merge"),
                    build_disposition("stop-here"),
                ],
                revalidate_at_dispatch=False,
                reportable=False,
            )
        )

    narration = (
        f"Ran ahead of you: inventoried {len(branches_report)} branch(es) and "
        f"{len(worktrees_report)} worktree(s); {len(directives)} mechanical directive(s) "
        f"computed, {len(judgment_points)} judgment point(s) remain."
    )

    envelope = build_envelope(
        artifact={"path": str(repo_root), "classification": "repo", "frontmatter": {}, "resolution": None},
        preflight={"current_branch": current, "main_branch": main_branch, "my_email": my_email},
        gates={
            "branches": branches_report,
            "worktrees": worktrees_report,
            "behind_main": behind_main,
            "relations": relations[:RELATIONS_CAP],
            **({"relations_omitted": len(relations) - RELATIONS_CAP} if len(relations) > RELATIONS_CAP else {}),
            **({"test_gate": test_gate} if test_gate else {}),
            **({"superseded_refused": superseded_refused} if superseded_refused else {}),
        },
        directives=directives,
        judgment_points=judgment_points,
        decisions={},
        narration=narration,
        next_move=None if not judgment_points else "Resolve the open judgment point(s), then re-run apply.",
    )
    return _summarize_envelope(envelope) if summary else envelope


def _summarize_envelope(envelope: dict[str, Any]) -> dict[str, Any]:
    """Compact decision object: counts and judgment-point ids only, no evidence blocks.

    The full `gates.branches`/`relations` evidence is what makes `brief --json` a
    context hazard on a chat-limited host; `--summary` keeps the decision surface
    (what would run, what needs a human) at a few hundred chars.
    """
    gates = envelope.get("gates") or {}
    summary_gates = {
        "branch_count": len(gates.get("branches") or []),
        "worktree_count": len(gates.get("worktrees") or []),
        "behind_main": gates.get("behind_main"),
        "relation_count": len(gates.get("relations") or []) + (gates.get("relations_omitted") or 0),
    }
    for key in ("test_gate", "superseded_refused"):
        if gates.get(key):
            summary_gates[key] = gates[key] if key == "superseded_refused" else True
    out = dict(envelope)
    out["gates"] = summary_gates
    out["directives"] = [
        {k: d[k] for k in ("op", "branch") if k in d} for d in (envelope.get("directives") or [])
    ]
    out["judgment_points"] = [{"id": jp.get("id")} for jp in (envelope.get("judgment_points") or [])]
    return out


_USAGE_TEXT = (
    "consolidate-assemble: usage: consolidate-assemble brief [--json] [--summary] [--full-evidence] "
    "[--superseded <branch>=<sha>]... | apply [...]\n"
    "  brief prints a readable report; --json prints the decision object as one JSON line;\n"
    "  --summary trims --json to counts and judgment-point ids (compact for chat-limited hosts)."
)


def main(argv: list[str]) -> int:
    import json
    import sys

    if not argv:
        print(_USAGE_TEXT, file=sys.stderr)
        return EXIT_USAGE

    if argv[0] in ("--help", "-h"):
        from coordinator_core.consolidate_assemble.apply import main_apply

        print(_USAGE_TEXT)
        print("")
        return main_apply(["--help"])

    subcmd, rest = argv[0], argv[1:]

    if subcmd == "apply":
        from coordinator_core.consolidate_assemble.apply import main_apply

        return main_apply(rest)

    if subcmd != "brief":
        print(f"consolidate-assemble: unknown subcommand {subcmd!r}", file=sys.stderr)
        return EXIT_USAGE

    superseded: dict[str, str] = {}
    args = list(rest)
    full_evidence = False
    as_json = False
    summary = False
    while args:
        flag = args.pop(0)
        if flag == "--full-evidence":
            full_evidence = True
            continue
        if flag == "--json":
            as_json = True
            continue
        if flag == "--summary":
            summary = True
            continue
        name, sep, sha = (args.pop(0) if args else "").partition("=")
        if flag != "--superseded" or not sep or not name or not sha:
            print(
                "consolidate-assemble: brief takes --json, --summary, --full-evidence and --superseded <branch>=<sha>",
                file=sys.stderr,
            )
            return EXIT_USAGE
        superseded[name] = sha

    try:
        brief_kwargs: dict[str, Any] = {}
        if superseded:
            brief_kwargs["superseded"] = superseded
        if full_evidence:
            brief_kwargs["full_evidence"] = True
        if summary:
            brief_kwargs["summary"] = True
            as_json = True  # the compact shape is JSON; the readable renderer needs the full envelope
        decision_object = brief(**brief_kwargs)
        if as_json:
            output = json.dumps(decision_object)
        else:
            from coordinator_core.consolidate_assemble.render import render_report

            output = render_report(decision_object)
    except Exception as exc:  # noqa: BLE001 - transport-failure backstop
        print(f"consolidate-assemble: transport failure: {exc}", file=sys.stderr)
        return EXIT_TRANSPORT_FAIL

    print(output)
    return EXIT_OK
