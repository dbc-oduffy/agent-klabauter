#!/usr/bin/env python3
"""output-tree-migrate -- move flat entries of month trees into `<tree>/<YYYY-MM>/` with a redirect index.

`output-tree-migrate.py (<tree> | --all) [--dry-run] [--repo-root PATH]`. A file or a run folder at a tree's
root moves whole by rename; the tracked ones then move in the git index with one write per tree. A dated name
takes its own month; an undated one takes the month its stem (the name up to the first dot) was first added, so
a plan and its sidecars stay together, or its mtime when git never held the stem. The tree's REDIRECTS.md
gets a row for each moved entry whose name does not give its month; the date in a name finds the rest. An entry with uncommitted changes, one a live run names, or one in a parked run's kept work is skipped and
listed, and the entries of its stem stay with it. A tree whose REDIRECTS.md is uncommitted is refused, unless the change is this tool's own unfinished
run, which is then completed. Undeclared state trees are listed, never moved. Nothing is committed. Exit 0
done, 1 conflict, refused tree or failed move, 2 the tool could not run.
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any


def _otl() -> ModuleType:
    """The lib module, imported on first use: a bin entrypoint stays inert at import."""
    lib = str(Path(__file__).resolve().parent.parent / "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    import output_tree_layout
    return output_tree_layout


def __getattr__(name: str) -> ModuleType:
    if name == "otl":
        return _otl()
    raise AttributeError(name)


_CODE_SUFFIXES = (".py", ".sh", ".json", ".yaml", ".yml", ".js", ".ts", ".ps1", ".toml", ".md")
_CODE_SKIP_PREFIXES = ("docs/", "state/", "archive/", "scratch/", ".coordinator-local/")
_CODE_MAX_BYTES = 512 * 1024
_ROW_RE = re.compile(r"^\|\s*(.+?)\s*\|\s*(.+?)\s*\|\s*$")
_INDEX_HEADER = ("| old path | new path |", "| --- | --- |")
_ENDED_STATES = frozenset({"landed", "shipped", "closed", "abandoned"})
_RUN_STAMP_RE = re.compile(r"(?<!\d)(20\d{6}T\d{6})(?!\d)")
_HELD_MARKERS = ("kept.json", "withheld-own-delta.json", "withheld-prints.json")


class MigrateError(Exception):
    pass


@dataclass
class TreePlan:
    tree: str
    moves: list = field(default_factory=list)  # (old, new, tracked), repo-relative
    skipped: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)
    unshardable: list = field(default_factory=list)
    refused: str = ""
    rebuild: bool = False  # an unfinished run is being completed: REDIRECTS.md is rebuilt from `base`
    base: bytes | None = None  # REDIRECTS.md at HEAD
    kept: list = field(default_factory=list)  # (old, new) already moved by the unfinished run
    staged: bool = False


def _engine() -> None:
    """Put the engine on sys.path; MigrateError when it does not import."""
    here = Path(__file__).resolve().parent
    try:
        try:
            import coordinator_core  # noqa: F401
        except ImportError:
            if str(here) not in sys.path:
                sys.path.insert(0, str(here))
            import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
            import cc_invoke
            cc_invoke.ensure_engine_on_path(__file__)
        import coordinator_core.git.run  # noqa: F401
    except ImportError as exc:
        raise MigrateError(f"the engine does not import: {exc}") from exc


def _call(root: Path, *args: str, **kwargs) -> Any:
    """One git call in `root` through the shared runner; returns its GitResult."""
    _engine()
    from coordinator_core.git.run import run_git
    return run_git(["--no-optional-locks", "-c", "core.quotepath=off", "-C", str(root), *args], **kwargs)


def _why(res) -> str:
    return "timed out" if res.timed_out else res.stderr.strip()


def _read(root: Path, *args: str, **kwargs) -> bytes:
    res = _call(root, *args, binary=True, **kwargs)
    if res.timed_out or res.returncode != 0:
        raise MigrateError(f"git {args[0]} failed: {_why(res)}")
    return res.stdout_bytes


def _git_z(root: Path, *args: str, **kwargs) -> list[str]:
    return [os.fsdecode(p) for p in _read(root, *args, **kwargs).split(b"\0") if p]


def _toplevel(start: Path) -> Path:
    _engine()
    from coordinator_core.git.repo_root import show_toplevel
    top = show_toplevel(str(start))
    if not top:
        raise MigrateError(f"not a git worktree: {start}")
    return Path(top)


def _head(tree: str, path: str) -> str:
    """The tree-root entry holding `path`."""
    return f"{tree}/{path[len(tree) + 1:].partition('/')[0]}"


def _through_link(root: Path, rel: str) -> bool:
    """True when `rel` under `root` is reached through a link, so a write there lands somewhere else."""
    expected = os.path.join(os.path.realpath(root), *rel.split("/"))
    return os.path.normcase(os.path.realpath(root / rel)) != os.path.normcase(expected)


def _index_refusal(root: Path, tree: str) -> str:
    """Why `tree` cannot take moves: it or its index is a link, or the index cannot be read back."""
    index_rel = f"{tree}/{_otl().REDIRECTS_NAME}"
    for rel in (tree, index_rel):
        if _through_link(root, rel):
            return f"{rel} is reached through a symlink"
    try:
        (root / index_rel).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError) as exc:
        return f"{index_rel} cannot be read: {exc}"
    return ""


def _proofs_folder() -> str:
    """The `state/warp` folder of per-commit test verdicts. It is no run: the paths in it are history."""
    _engine()
    from coordinator_core.ops.clean_clone_proof_contract import VERDICT_PATH_TEMPLATE
    return VERDICT_PATH_TEMPLATE.split("/")[-2]


def _token_run_ids(root: Path) -> set[str]:
    """Run ids holding a live run token."""
    try:
        _engine()
        from coordinator_core.ops.dispatch_emit import run_token
    except (ImportError, MigrateError) as exc:
        raise MigrateError(f"cannot read the live run tokens: the engine does not import: {exc}") from exc
    try:
        return {r["run_id"] for r in run_token.live_records(root)}
    except Exception as exc:
        raise MigrateError(f"cannot read the live run tokens: {exc}") from exc


def _owner(record: Path) -> object:
    """The `session_id` in a run record; None when the file is absent. Raises when it is there and cannot be read."""
    try:
        return json.loads(record.read_text(encoding="utf-8")).get("session_id")
    except FileNotFoundError:
        return None


def _given_up(root: Path, run_id: str) -> bool:
    """True for a run without a recorded end that nobody will take up again: the date in its id is past the engine's
    horizon for stale runs, no resume can progress it, and the engine says it holds no claim, or no index entry,
    token, submission or stage names an owner for it. Any doubt answers False: the run stays live."""
    stamp = _RUN_STAMP_RE.search(run_id)
    if stamp is None:
        return False
    try:
        _engine()
        from coordinator_core.ops.dispatch_emit import (
            halted_run, halted_withheld_index, live_run_index, run_terminality, run_token)
        from coordinator_core.ops.dispatch_emit.halt_resume_record import MISSING, STALLED
        started = calendar.timegm(time.strptime(stamp.group(1), "%Y%m%dT%H%M%S"))
        if started >= halted_withheld_index.stale_horizon()[0] / 1_000_000_000:
            return False
        marker = halted_run.read_strict(root / "state" / "warp" / run_id)
        if marker is not None:
            # invariant: `reconcile=False`, or a dry run would stamp the run's records.
            verdict = run_terminality.classify_marker(root, run_id, marker, reconcile=False)
            if not verdict["terminal"] or verdict["resumable"]:
                return False
        if live_run_index.run_holds_no_claim(root, run_id):
            return True
        index = live_run_index.index_path(root)
        if index is None:
            return False
        raw = live_run_index._bounded_read_with_fallback(root, index, live_run_index.WRITE_DEADLINE_MS)
        if raw is STALLED or (raw is not MISSING and (run_id.encode() in raw or not json.loads(raw))):
            return False
        # trap: the engine's own readers answer an unreadable record like an absent one, which here would free the run.
        token = run_token._read_rec(root, run_id)
        if token is None and run_token._present(root, run_id):
            return False
        return not ((token or {}).get("session_id")
                    or _owner(live_run_index.warp_live._submission_path(root, run_id))
                    or _owner(root / "state" / "warp" / run_id / "run-stage.json"))
    except Exception:  # noqa: BLE001 -- a run that cannot be judged keeps its files
        return False


def _run_state(root: Path, run_dir: Path, run_id: str) -> str:
    """`ended`, `parked` (ended, with work kept to land later) or `live`, for a run with no live token."""
    has_outcome = (run_dir / "run-outcome.json").is_file()
    has_marker = (run_dir / "halted.json").is_file()
    if has_outcome and not has_marker:
        return "ended"
    tracked = _otl().resolve(f"state/run-evidence/{run_id}/outcome.json", root)
    try:
        state = json.loads((root / tracked).read_text(encoding="utf-8"))["state"]
    except FileNotFoundError:
        state = None
    except (OSError, ValueError, KeyError, TypeError):
        return "live"
    if not (isinstance(state, str) and state in _ENDED_STATES):
        # A recorded state that is no end needs its halt marker to be judged by.
        if (state is not None and not has_marker) or not _given_up(root, run_id):
            return "live"
    return "parked" if any((run_dir / m).is_file() for m in _HELD_MARKERS) else "ended"


def _raise_walk(exc: OSError) -> None:
    if not isinstance(exc, FileNotFoundError):
        raise MigrateError(f"cannot read a live run's folder {exc.filename}: {exc.strerror}")


def live_names(root: Path, trees: list[str]) -> tuple[dict[str, str], set[str]]:
    """`({tree entry: run id naming it}, live run ids)` for the given trees. A parked run holds only the paths
    its `_HELD_MARKERS` files list: the work that can still land there."""
    warp = root / "state" / "warp"
    try:
        runs = sorted(os.listdir(warp))
    except FileNotFoundError:
        return {}, set()
    except OSError as exc:
        raise MigrateError(f"cannot list {warp}: {exc}") from exc
    ids = _token_run_ids(root)
    proofs = _proofs_folder()
    states = {r: "live" if r in ids else _run_state(root, warp / r, r)
              for r in runs if r != proofs and (warp / r).is_dir()}
    live = [r for r, state in states.items() if state == "live"]
    named: dict[str, str] = {}
    alternation = b"|".join(re.escape(t.encode()) for t in sorted(trees, key=len, reverse=True))
    rx = re.compile(rb"(?<![A-Za-z0-9_-])(" + alternation + rb")/+([^/\s\"'`<>|]+)")
    for run, state in states.items():
        if state == "ended":
            continue
        for dirpath, dirs, files in os.walk(warp / run, onerror=_raise_walk):
            if state == "parked":
                dirs.clear()
                files = [f for f in files if f in _HELD_MARKERS]
            for name in files:
                if not name.endswith((".json", ".md")):
                    continue
                path = os.path.join(dirpath, name)
                try:
                    with open(path, "rb") as fh:
                        data = fh.read()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise MigrateError(f"cannot read a live run's file {path}: {exc}") from exc
                data = data.replace(b"\\\\", b"/").replace(b"\\", b"/")
                for m in rx.finditer(data):
                    token = m.group(2).decode("utf-8", errors="replace")
                    for entry in (token, token.rstrip(".,;:!?)]}*")):
                        named.setdefault(f"{m.group(1).decode()}/{entry}", run)
    return named, ids | set(live)


def _run_for(rel: str, named: dict[str, str], run_ids: set[str]) -> str | None:
    if rel in named:
        return named[rel]
    name = rel.rsplit("/", 1)[1]
    stems = [name] + [name[:i] for i, c in enumerate(name) if c in ".-_"]
    return next((s for s in stems if s in run_ids), None)


def _added_months(root: Path, tree: str) -> dict[str, str]:
    """`{tree entry: YYYY-MM it was first added}` from one log over the tree."""
    # bulk: a log over a large tree outruns the local budget.
    tokens = _git_z(root, "log", "-m", "--no-renames", "--diff-filter=A", "--name-only", "-z",
                    "--date=format:%Y-%m", "--format=%x01%ad", "--", tree + "/", bulk=True)
    months: dict[str, str] = {}
    month = ""
    for token in tokens:
        for part in token.split("\n"):
            if part.startswith("\x01"):
                month = part[1:]
            elif part.startswith(tree + "/"):
                entry = _head(tree, part)
                months[entry] = min(month, months.get(entry, month))
    return months


def _stem(entry: str) -> str:
    folder, _, name = entry.rpartition("/")
    return f"{folder}/{name.split('.', 1)[0] or name}"


def _stem_months(months: dict[str, str]) -> dict[str, str]:
    """`{entry path up to its name's first dot: earliest month}`; moved and skipped siblings count too."""
    stems: dict[str, str] = {}
    for entry, month in months.items():
        stem = _stem(entry)
        stems[stem] = min(month, stems.get(stem, month))
    return stems


def _resume(root: Path, out: TreePlan, code: str, deleted: list[str]) -> None:
    """Take up this tool's own unfinished run, or refuse the tree, whose REDIRECTS.md has a change."""
    tree = out.tree
    index_rel = f"{tree}/{_otl().REDIRECTS_NAME}"
    refusal = f"{index_rel} has an uncommitted change"
    out.refused = _index_refusal(root, tree)
    if out.refused:
        return
    head = None
    if code != "??" and code[0] != "A":
        head = _read(root, "cat-file", "blob", f"HEAD:{index_rel}")
    try:
        disk = (root / index_rel).read_bytes()
        had = _table(head)[1]
        added = {o: n for o, n in _table(disk)[1].items() if had.get(o) != n}
    except (FileNotFoundError, UnicodeError):
        out.refused = refusal
        return
    pairs = []
    for quoted_old, quoted_new in added.items():
        old, new = quoted_old.strip("`"), quoted_new.strip("`")
        name = old[len(tree) + 1:]
        if (not old.startswith(tree + "/") or "/" in name or quoted_old != f"`{old}`" or quoted_new != f"`{new}`"
                or not re.fullmatch(re.escape(tree) + r"/\d{4}-\d{2}/" + re.escape(name), new)):
            out.refused = refusal
            return
        pairs.append((old, new))
    if not pairs or _index_text(tree, head, pairs) != disk:
        out.refused = refusal
        return
    lost = {_head(tree, p) for p in deleted}
    unfinished = False
    for old, new in pairs:
        on_old, on_new = os.path.lexists(root / old), os.path.lexists(root / new)
        if on_new and old in lost:
            unfinished = True
            if not on_old:
                out.moves.append((old, new, True))
        elif on_new:
            out.kept.append((old, new))
        elif on_old:
            unfinished = True
    # A finished run leaves REDIRECTS.md staged; unstaged with moved entries, it died before `git add`.
    if not unfinished and not (out.kept and code[0] in " ?"):
        out.refused = refusal
        if out.kept:
            out.refused += (f", left staged by a finished run: commit it, or `git restore --staged {index_rel}` "
                            "and run again to rebuild it")
        out.kept.clear()
        return
    out.rebuild, out.base, out.staged = True, head, code[0] not in " ?"


def plan_tree(root: Path, tree: str, entries: list[str], named: dict[str, str], run_ids: set[str],
              files: list[str]) -> TreePlan:
    """Decide, for each flat entry of `tree`, whether it moves and where. `files` is the repo's tracked paths."""
    out = TreePlan(tree)
    out.refused = _index_refusal(root, tree) if entries else ""
    if out.refused:
        return out
    status = _git_z(root, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--", tree)
    index_rel = f"{tree}/{_otl().REDIRECTS_NAME}"
    dirty: dict[str, str] = {}
    index_code = ""
    deleted: list[str] = []
    for line in status:
        code, path = line[:2], line[3:].rstrip("/")
        if path == index_rel:
            index_code = code
        elif path.startswith(tree + "/"):
            kind = "untracked" if code == "??" else "staged" if code[0] != " " else "unstaged"
            dirty.setdefault(_head(tree, path), f"{kind} change at {path}")
            if code[1] == "D":
                deleted.append(path)
    if index_code:
        _resume(root, out, index_code, deleted)
    if out.refused or not entries:
        return out
    tracked = {_head(tree, p) for p in files if p.startswith(tree + "/")}
    added: dict[str, str] | None = None
    moves: list = []
    stay: dict[str, str] = {}  # {stem: an entry of it that does not move}
    for rel in entries:
        name = rel[len(tree) + 1:]
        run = _run_for(rel, named, run_ids)
        if run:
            out.skipped.append(f"{rel} -- named by live run {run}")
            stay.setdefault(_stem(rel), rel)
            continue
        if rel in dirty:
            out.skipped.append(f"{rel} -- uncommitted: {dirty[rel]}")
            stay.setdefault(_stem(rel), rel)
            continue
        month = _otl().month_for(tree, name, root)
        if month is None:
            if added is None:
                added = _stem_months(_added_months(root, tree))
            month = added.get(_stem(rel))
            if not month and rel in tracked:
                out.unshardable.append(f"{rel} -- undated and git log shows no commit adding it")
                stay.setdefault(_stem(rel), rel)
                continue
        try:
            stat = os.lstat(root / rel)
        except FileNotFoundError:
            out.skipped.append(f"{rel} -- vanished")
            continue
        if month is None:
            month = time.strftime("%Y-%m", time.localtime(stat.st_mtime))
        new = f"{tree}/{month}/{name}"
        if os.path.islink(root / rel):
            out.skipped.append(f"{rel} -- symlink: a relative target would break one folder down")
            stay.setdefault(_stem(rel), rel)
            continue
        if _through_link(root, f"{tree}/{month}"):
            out.conflicts.append(f"{rel} -> {new} -- {tree}/{month} is a symlink")
            stay.setdefault(_stem(rel), rel)
            continue
        if os.path.lexists(root / new):
            out.conflicts.append(f"{rel} -> {new} -- destination exists")
            stay.setdefault(_stem(rel), rel)
            continue
        moves.append((rel, new, rel in tracked))
    for move in moves:
        kept_with = stay.get(_stem(move[0]))
        if kept_with:
            out.skipped.append(f"{move[0]} -- kept with {kept_with}")
        else:
            out.moves.append(move)
    return out


def code_refs(root: Path, trees: list[str], files: list[str]) -> dict[str, list[str]]:
    """Per tree, `path:line: text` rows for tracked code files outside docs/state/archive/scratch naming it."""
    rows: dict[str, list[str]] = {t: [] for t in trees}
    matchers = [(t, t.encode(), re.compile(re.escape(t) + "/")) for t in trees]
    for rel in files:
        if rel.startswith(_CODE_SKIP_PREFIXES) or not rel.endswith(_CODE_SUFFIXES):
            continue
        path = root / rel
        try:
            if path.stat().st_size > _CODE_MAX_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        hits = [(t, rx) for t, needle, rx in matchers if needle in data]
        if not hits:
            continue
        for n, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
            for t, rx in hits:
                if rx.search(line):
                    rows[t].append(f"{rel}:{n}: {line.strip()[:160]}")
    return rows


def _table(data: bytes | None) -> tuple[list[str], dict[str, str], list[str]]:
    """A redirect index as (text above the table, {old cell: new cell}, text below it)."""
    prefix: list[str] = []
    suffix: list[str] = []
    rows: dict[str, str] = {}
    for line in (data or b"").decode("utf-8").splitlines():
        m = _ROW_RE.match(line)
        if m and not set(m.group(1)) <= set("- ") and m.group(1).casefold() != "old path":
            rows[m.group(1)] = m.group(2)
        elif not m:
            (suffix if rows else prefix).append(line)
    return prefix, rows, suffix


def _index_text(tree: str, base: bytes | None, moves: list[tuple[str, str]]) -> bytes:
    """`base` with `moves` merged in as a sorted `| old | new |` table; text outside the table is kept."""
    prefix, rows, suffix = _table(base)
    if base is None:
        prefix = [f"# {tree} redirect index", "", f"Entries moved under `{tree}/<YYYY-MM>/`.", ""]
    for old, new in moves:
        rows[f"`{old}`"] = f"`{new}`"
    while prefix and not prefix[-1].strip():
        prefix.pop()
    table = list(_INDEX_HEADER) + [f"| {o} | {n} |" for o, n in sorted(rows.items())]
    return ("\n".join(prefix + [""] + table + suffix) + "\n").encode("utf-8")


def _needing_a_row(root: Path, tree: str, moved: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The moves the shard rule does not already find: rows for the others made indexes past the commit size limit."""
    otl = _otl()

    def by_rule(old: str) -> str | None:
        try:
            return otl.shard_path(tree, old, root)
        except ValueError:
            return None

    return [(old, new) for old, new in moved if by_rule(old) != new]


def _replace_index(index: Path, data: bytes | None) -> None:
    """Swap the index in whole; None removes it."""
    if data is None:
        index.unlink(missing_ok=True)
        return
    fresh = index.with_name(f"{index.name}.{os.getpid()}.tmp")
    try:
        fresh.write_bytes(data)
        os.replace(fresh, index)
    finally:
        fresh.unlink(missing_ok=True)


def _staged_rows(root: Path, tree: str) -> dict[str, list[tuple[bytes, bytes, bytes, str]]]:
    """`{tree entry: [(mode, sha, stage, path)]}` from the git index."""
    rows: dict[str, list[tuple[bytes, bytes, bytes, str]]] = {}
    for record in _read(root, "ls-files", "-s", "-z", "--", tree + "/").split(b"\0"):
        if not record:
            continue
        meta, _tab, raw = record.partition(b"\t")
        mode, sha, stage = meta.split()
        path = os.fsdecode(raw)
        rows.setdefault(_head(tree, path), []).append((mode, sha, stage, path))
    return rows


def _write_moves(root: Path, rows: dict, indexed: list[tuple[str, str]], renamed: list[tuple[str, str]]) -> None:
    """Move `indexed` entries in the git index in one write; a rejected write renames `renamed` back."""
    payload: list[bytes] = []
    for old, new in indexed:
        for mode, sha, _stage, path in rows.get(old, ()):
            payload.append(b"0 " + b"0" * len(sha) + b"\t" + os.fsencode(path) + b"\0")
            payload.append(mode + b" " + sha + b" 0\t" + os.fsencode(new + path[len(old):]) + b"\0")
    if not payload:
        return
    # bulk: a kill during the index write costs a recovery.
    res = _call(root, "update-index", "-z", "--index-info", input=b"".join(payload), bulk=True)
    if res.timed_out:
        raise MigrateError("git update-index timed out; the moved entries are left in place, run the command "
                           "again. The killed git can leave index.lock in the git dir: remove it first, once "
                           "no git process is running.")
    if res.returncode != 0:
        for old, new in reversed(renamed):
            if not os.path.lexists(root / old):
                os.replace(root / new, root / old)
        raise MigrateError(f"git update-index failed: {res.stderr.strip()}")


def apply_moves(root: Path, moves: list[tuple[str, str, bool]], vanished: list[str]) -> None:
    """Rename each entry of one tree into its month folder, then move the tracked ones in the git index at once.

    An entry already at its new path is indexed without a rename. A source that is gone is appended to
    `vanished`. An index write git rejects undoes this call's renames; one that times out does not.
    """
    if not moves:
        return
    tree = moves[0][0].rsplit("/", 1)[0]
    rows = _staged_rows(root, tree) if any(t for _o, _n, t in moves) else {}
    for old, _new, tracked in moves:
        if tracked and any(mode == b"160000" or stage != b"0" for mode, _sha, stage, _p in rows.get(old, ())):
            raise MigrateError(f"{old} holds a submodule or an unmerged path; nothing moved")
    renamed: list[tuple[str, str]] = []
    indexed: list[tuple[str, str]] = []
    try:
        for dest in sorted({new.rsplit("/", 1)[0] for _o, new, _t in moves}):
            (root / dest).mkdir(parents=True, exist_ok=True)
        for old, new, tracked in moves:
            if os.path.lexists(root / new):
                if os.path.lexists(root / old):
                    raise MigrateError(f"cannot move {old}: {new} already exists")
            else:
                try:
                    os.replace(root / old, root / new)
                except FileNotFoundError:
                    vanished.append(old)
                    continue
                renamed.append((old, new))
            if tracked:
                indexed.append((old, new))
    finally:
        _write_moves(root, rows, indexed, renamed)


def _apply_tree(root: Path, plan: TreePlan) -> bool:
    """Move one tree's entries and index what moved; False when a move failed."""
    # invariant: every row is on disk before its entry moves, so an interrupted run can be completed; the rows
    # the shard rule makes needless go once all entries are where they belong.
    index = root / plan.tree / _otl().REDIRECTS_NAME
    if plan.rebuild:
        before = plan.base
    else:
        before = index.read_bytes() if index.is_file() else None

    def publish(rows: list[tuple[str, str]]) -> None:
        _replace_index(index, _index_text(plan.tree, before, rows) if rows else before)

    planned = [(o, n) for o, n, _t in plan.moves]
    publish(plan.kept + planned)
    vanished: list[str] = []
    error = None
    try:
        apply_moves(root, plan.moves, vanished)
    except (MigrateError, OSError) as exc:
        error = exc
    done = [(o, n) for o, n in planned
            if os.path.lexists(root / n) and not os.path.lexists(root / o)]
    for old in vanished:
        print(f"skipped: {old} -- vanished")
    settled = plan.kept + done
    # A MigrateError can leave the git index behind the files; the next run then needs every row.
    lasting = settled if isinstance(error, MigrateError) else _needing_a_row(root, plan.tree, settled)
    if lasting != plan.kept + planned:
        publish(lasting)
    rel = index.relative_to(root).as_posix()
    # Staged with the renames: a commit scoped to `<tree>/` skips an untracked index.
    if (index.is_file() or plan.staged) if plan.rebuild else bool(done) and index.is_file():
        res = _call(root, "add", "--", rel)
        if res.returncode != 0 and _call(root, "check-ignore", "-q", "--", rel).returncode != 0:
            error = error or MigrateError(f"git add {rel} failed: {_why(res)}")
    if done:
        print(f"# applied {len(done)} move(s), {len(lasting)} with a row in {rel}; nothing committed")
    if error:
        print(f"{plan.tree}: {error}", file=sys.stderr)
    return error is None


def _select_trees(root: Path, tree_arg: str | None) -> list[str]:
    otl = _otl()
    month_trees = list(otl.trees(root))
    if tree_arg is None:
        return month_trees
    tree = otl.tree_of(otl._norm(tree_arg))
    if tree in month_trees:
        return [tree]
    if tree in otl.undeclared_trees(root):
        raise MigrateError(f"{tree!r} is not a LAYOUT tree: undeclared, not moved; its owner adds a row "
                           f"to {otl.REPO_LAYOUT_REL}")
    raise MigrateError(f"{tree!r} is not a LAYOUT tree; known: {', '.join(month_trees)}")


def _migrate(args) -> int:
    started = time.monotonic()
    otl = _otl()
    root = _toplevel(Path(args.repo_root) if args.repo_root else Path.cwd())
    trees = _select_trees(root, args.tree)
    entries: dict[str, list[str]] = {t: [] for t in trees}
    for rel in otl.stray_entries(root):
        parent = rel.rsplit("/", 1)[0]
        if parent in entries:
            entries[parent].append(rel)
    occupied = [t for t in trees if entries[t]]
    named, run_ids = live_names(root, occupied) if occupied else ({}, set())
    files = _git_z(root, "ls-files", "-z")
    plans = [plan_tree(root, t, entries[t], named, run_ids, files) for t in trees if (root / t).is_dir()]
    refs = code_refs(root, [p.tree for p in plans], files)
    failed = False
    total = 0
    for p in plans:
        for old, new, _tracked in p.moves:
            print(f"{old} -> {new}")
        for line in p.skipped:
            print(f"skipped: {line}")
        for line in p.conflicts:
            print(f"conflict: {line}")
        for line in p.unshardable:
            print(f"unshardable: {line}")
        if p.refused:
            print(f"refused: {p.tree} -- {p.refused}")
        print(f"# code paths naming {p.tree}/ (repo {root.name}): {len(refs[p.tree])}")
        for r in refs[p.tree]:
            print(f"code-ref: {r}")
        total += len(p.moves)
        failed = failed or bool(p.conflicts or p.refused)
        if args.dry_run:
            continue
        if (p.moves or p.rebuild) and not _apply_tree(root, p):
            return 1
    for tree in otl.undeclared_trees(root):
        print(f"undeclared: {tree} -- not moved; its owner adds a row to {otl.REPO_LAYOUT_REL}")
    if args.dry_run:
        print(f"# dry run: {total} move(s)")
    elif not total:
        print("# nothing to move")
    print(f"# cost: wall={time.monotonic() - started:.2f}s tracked-files-in-repo={len(files)} "
          f"enumeration=git-ls-files")
    return 1 if failed else 0


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    which = ap.add_mutually_exclusive_group(required=True)
    which.add_argument("tree", nargs="?", help="month tree to re-shard, e.g. docs/plans")
    which.add_argument("--all", action="store_true", help="every month tree, shared and repo rows")
    ap.add_argument("--dry-run", action="store_true", help="print what would happen; change nothing")
    ap.add_argument("--repo-root", metavar="PATH", default=None, help="repo root (default: git toplevel of cwd)")
    args = ap.parse_args(argv)
    try:
        return _migrate(args)
    except (MigrateError, _otl().LayoutCheckError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
