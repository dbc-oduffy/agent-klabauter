"""File store for the PM rulings register: one yaml file per ruling under state/pm-rulings/.

Reads and writes are in-process (no subprocess). The caller supplies the main worktree
root; this module resolves nothing from git.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Iterator, Sequence

from coordinator_core.rulings.citations import full_text_pointers, read_full_text
from coordinator_core.rulings.contract import (
    REGISTER_DIR,
    STATUS_ACCEPTED,
    STATUS_SUPERSEDED,
    STATUSES,
    Refusal,
    Ruling,
)
from coordinator_core.session import record_homes
from coordinator_core.session.declared_writes import declare_write
from coordinator_core.session.output_tree_layout import is_month_dir

_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")


def register_dir(worktree_root: Path | str) -> Path:
    """Directory holding the register's yaml files under `worktree_root`."""
    return Path(worktree_root) / REGISTER_DIR


DECISION_DIRS = ("docs/decisions", "coordinator/docs/decisions")
APM_DIR = record_homes.home_rel("apm-rulings")
PROSE_ONLY_OWED = "prose-only-owed"

_STATUS_ACCEPTED_RE = re.compile(r"^status:[ \t]*['\"]?accepted['\"]?[ \t]*$", re.MULTILINE)
_PM_HEADING_RE = re.compile(r"^##[ \t]+PM verbatim[ \t]*$", re.MULTILINE | re.IGNORECASE)
_SCOPE_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_./-]{2,}")
_SCOPE_STOPWORDS = frozenset(
    "the and are not its for with one only all any but can from has have into new now off our out "
    "own per than that them then this was were who why yet".split()
)
_FM_HEAD_BYTES = 6000
_READ_BOUND_S = 0.15
_MAX_STALLS = 2
# (path, marker) -> ((mtime_ns, size), Ruling | None); in-process only, problems never cached.
_FEED_CACHE: dict[tuple[str, str], tuple[tuple[int, int], Ruling | None]] = {}


_REGISTER_CACHE: dict[str, tuple[tuple[int, int], Ruling | None, str]] = {}
_REC = threading.local()


class ReadLog:
    """What one `recording()` block read: each path with its stat signature taken before the read
    (None when absent), and whether any read failed with an OSError or stalled."""

    def __init__(self) -> None:
        self.sigs: dict[str, tuple[int, int] | None] = {}
        self.failed = False


@contextlib.contextmanager
def recording() -> "Iterator[ReadLog]":
    """Collect, in a `ReadLog`, the files the store reads on this thread inside the block."""
    log, prev = ReadLog(), getattr(_REC, "log", None)
    _REC.log = log
    try:
        yield log
    finally:
        _REC.log = prev


def path_signature(path: Path | str) -> tuple[int, int] | None:
    """(mtime_ns, size) of `path`, None when it does not exist; any other OSError raises."""
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (st.st_mtime_ns, st.st_size)


def note_path(path: Path | str) -> None:
    """Record `path` and its current signature in the active `recording()`; a no-op outside one."""
    log = getattr(_REC, "log", None)
    if log is None or str(path) in log.sigs:
        return
    try:
        log.sigs[str(path)] = path_signature(path)
    except OSError:
        log.failed = True


def note_failure() -> None:
    """Mark the active `recording()` as holding a read that failed or stalled: its verdict is not cacheable."""
    log = getattr(_REC, "log", None)
    if log is not None:
        log.failed = True


def state_signature(worktree_root: Path | str) -> tuple:
    """Name, mtime_ns and size of every file in the sources `scan` reads: `state/pm-rulings`
    (`*.yaml` and the old verbatim feed), its `_verbatims/` month files, `docs/decisions`,
    `coordinator/docs/decisions` and `state/apm-rulings` with its month folders (`*.md`). One
    listing per directory; equal signatures mean `scan` reads the same bytes."""
    base = Path(worktree_root)
    out = []
    apm_months = (f"{APM_DIR}/{m.name}" for m in _month_folders(base / APM_DIR))
    for rel, wanted in (
        (REGISTER_DIR, lambda n: n.endswith(".yaml") or n == "_verbatims.jsonl"),
        (VERBATIM_DIR, lambda n: n.endswith(".jsonl")),
        *((r, lambda n: n.endswith(".md")) for r in (*DECISION_DIRS, APM_DIR, *apm_months)),
    ):
        entries: list[tuple] = []
        try:
            with os.scandir(base / rel) as it:
                for e in it:
                    if wanted(e.name):
                        try:
                            st = e.stat()
                            entries.append((e.name, st.st_mtime_ns, st.st_size))
                        except OSError:
                            entries.append((e.name, None, None))
        except (FileNotFoundError, NotADirectoryError):
            pass
        entries.sort(key=lambda t: t[0])
        out.append((rel, tuple(entries)))
    return tuple(out)


def _register_scan(worktree_root: Path | str) -> tuple[list[Ruling], list[Refusal]]:
    from coordinator_core.frontmatter.yaml_load import safe_load

    rulings: list[Ruling] = []
    problems: list[Refusal] = []
    d = register_dir(worktree_root)
    if not d.is_dir():
        return rulings, problems
    for path in sorted(d.glob("*.yaml")):
        key = str(path)
        try:
            st = path.stat()
            sig = (st.st_mtime_ns, st.st_size)
            hit = _REGISTER_CACHE.get(key)
            if hit is not None and hit[0] == sig:
                ruling, reason = hit[1], hit[2]
            else:
                try:
                    ruling, reason = Ruling.from_dict(safe_load(path.read_text(encoding="utf-8"))), ""
                except OSError:
                    raise
                except Exception as exc:  # yaml errors and ValueError mean one bad file, stable until it changes
                    ruling, reason = None, f"unreadable: {exc}"
                _REGISTER_CACHE[key] = (sig, ruling, reason)
        except OSError as exc:
            note_failure()
            problems.append({"id": path.stem, "reason": f"unreadable: {exc}"})
            continue
        if ruling is None:
            problems.append({"id": path.stem, "reason": reason})
        else:
            rulings.append(ruling)
    return rulings, problems


def _split(text: str) -> tuple[str, str] | None:
    from coordinator_core.frontmatter.primitives import split_frontmatter

    parts = split_frontmatter(text)
    if parts is None:
        return None
    return parts.fm_text, parts.body_with_leading_newline


def _section(body: str, heading_re: re.Pattern[str]) -> str:
    m = heading_re.search(body)
    if m is None:
        return ""
    rest = body[m.end():]
    nxt = re.search(r"^##[ \t]", rest, re.MULTILINE)
    return (rest[: nxt.start()] if nxt else rest).strip()


def _title_scope(*parts: str) -> list[str]:
    seen: dict[str, None] = {}
    for p in parts:
        for tok in _SCOPE_WORD_RE.findall(p.lower()):
            tok = tok.rstrip("./-")
            if tok not in _SCOPE_STOPWORDS:
                seen.setdefault(tok, None)
    return list(seen)


def _enforcement_of(fm: dict) -> str | None:
    for key in ("enforced_by", "enforcement"):
        v = fm.get(key)
        if isinstance(v, (list, tuple)):
            v = next((x for x in v if isinstance(x, str) and x.strip()), None)
        if isinstance(v, str) and v.strip() and v.strip() != PROSE_ONLY_OWED:
            return v.strip()
    return None


def _scope_of(fm: dict, *fallback: str) -> list[str]:
    scope = fm.get("scope")
    if isinstance(scope, str):
        scope = [scope]
    if isinstance(scope, (list, tuple)) and any(isinstance(s, str) and s.strip() for s in scope):
        return [s for s in scope if isinstance(s, str)]
    return _title_scope(*fallback)


def _is_pm_decision(fm: dict, body: str) -> bool:
    if _PM_HEADING_RE.search(body):
        return True
    authority = fm.get("authority")
    if isinstance(authority, str) and authority.strip().upper().startswith("PM"):
        return True
    deciders = fm.get("deciders")
    if isinstance(deciders, str):
        deciders = [deciders]
    if isinstance(deciders, (list, tuple)):
        return any(isinstance(d, str) and d.strip().endswith("(PM)") for d in deciders)
    return False


def _decision_ruling(path: Path, rel: str, fm: dict, body: str) -> Ruling | None:
    """A Ruling from a PM-accepted decision record, or None when the record is not PM-accepted."""
    if str(fm.get("status", "")).strip().lower() != "accepted" or not _is_pm_decision(fm, body):
        return None
    title = str(fm.get("title", "") or "")
    text = _section(body, _PM_HEADING_RE)
    if not text:
        summary = fm.get("summary")
        text = summary.strip() if isinstance(summary, str) and summary.strip() else title
    created = fm.get("created") or fm.get("date") or ""
    raw = {
        "id": path.stem, "pm_turn": rel, "scope": _scope_of(fm, title, path.stem),
        "text": text, "status": "accepted", "enforcement": _enforcement_of(fm),
        "recorded": created.isoformat() if hasattr(created, "isoformat") else str(created),
        "targets": fm.get("targets"),
    }
    return Ruling.from_dict(raw)


def _apm_ruling(path: Path, fm: dict, body: str) -> Ruling | None:
    """A Ruling from an APM memo whose frontmatter `relays_pm_turn:` cites the PM turn it relays."""
    turn = fm.get("relays_pm_turn")
    if not isinstance(turn, str) or not turn.strip():
        return None
    status = fm.get("status", "accepted")
    if status != "accepted":
        return None
    lines = body.strip().splitlines()
    if lines and lines[0].startswith("# "):
        lines = lines[1:]
    title = str(fm.get("title", "") or "")
    created = fm.get("created") or ""
    raw = {
        "id": path.stem, "pm_turn": turn.strip(), "scope": _scope_of(fm, title, path.stem),
        "text": "\n".join(lines).strip() or title, "status": "accepted",
        "enforcement": _enforcement_of(fm),
        "recorded": created.isoformat() if hasattr(created, "isoformat") else str(created),
        "targets": fm.get("targets"),
    }
    return Ruling.from_dict(raw)


class _ReadStalled(TimeoutError):
    pass


def _read_bytes(path: Path, limit: int | None) -> bytes:
    with open(path, "rb") as fh:
        return fh.read() if limit is None else fh.read(limit)


def _bounded_read(path: Path, limit: int | None) -> bytes:
    """`_read_bytes` abandoned after `_READ_BOUND_S`; a stalled read leaves a daemon thread behind."""
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["data"] = _read_bytes(path, limit)
        except BaseException as exc:  # handed to the caller thread
            box["exc"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(_READ_BOUND_S)
    if t.is_alive():
        raise _ReadStalled(f"read stalled past {_READ_BOUND_S}s")
    if "exc" in box:
        raise box["exc"]
    return box["data"]


def _read_ruling(path: Path, rel_dir: str, marker: str, build, safe_load) -> Ruling | None:
    """The Ruling `build` extracts from one feed file, reading the head first and the full body
    only for a record that passes the head prefilter (or needs the body for the PM heading)."""
    raw = _bounded_read(path, _FM_HEAD_BYTES)
    head = raw.decode("utf-8", errors="ignore" if len(raw) >= _FM_HEAD_BYTES else "strict")
    if marker == "decision":
        if not _STATUS_ACCEPTED_RE.search(head):
            return None
        head_pm = "(PM)" in head or "authority:" in head
    elif marker not in head:
        return None
    else:
        head_pm = True
    text = head if len(raw) < _FM_HEAD_BYTES else _bounded_read(path, None).decode("utf-8")
    if not head_pm and not _PM_HEADING_RE.search(text):
        return None
    parts = _split(text)
    if parts is None:
        return None
    fm = safe_load(parts[0])
    if not isinstance(fm, dict):
        return None
    if marker != "decision":
        return build(path, fm, parts[1])
    return build(path, f"{rel_dir}/{path.name}", fm, parts[1])


def _month_folders(d: Path) -> list[Path]:
    """Sorted `<YYYY-MM>` subfolders of `d`; a missing `d` has none."""
    try:
        with os.scandir(d) as it:
            return sorted(Path(e.path) for e in it if is_month_dir(e.name) and e.is_dir())
    except (FileNotFoundError, NotADirectoryError):
        return []


def _md_entries(d: Path, *, months: bool = False) -> list[tuple[Path, Any]]:
    """Name-sorted (path, stat) for each `*.md` file in `d`, and in its month folders when `months`.

    A directory's mtime does not move on an in-place file edit (NTFS and POSIX alike), so it
    cannot gate the cache. On Windows `DirEntry.stat()` is served from the listing itself, so the
    per-file mtime/size signal costs no per-file syscall; on POSIX it is one stat per file.
    """
    out: list[tuple[Path, Any]] = []
    for folder in (d, *(_month_folders(d) if months else ())):
        with os.scandir(folder) as it:
            for e in it:
                if e.name.endswith(".md"):
                    try:
                        if e.is_file():
                            out.append((Path(e.path), e.stat()))
                    except OSError:
                        continue
    out.sort(key=lambda t: t[0].name)
    return out


def _feed_scan(
    worktree_root: Path | str, rel_dir: str, marker: str, build, taken: set[str],
    rulings: list[Ruling], problems: list[Refusal],
) -> None:
    """Add the rulings `build` extracts from `rel_dir/*.md`; `marker` is a cheap substring
    prefilter on the file head so unrelated records are never yaml-parsed."""
    from coordinator_core.frontmatter.yaml_load import safe_load

    d = Path(worktree_root) / rel_dir
    if not d.is_dir():
        return
    stalls = 0
    for path, st in _md_entries(d, months=rel_dir == APM_DIR):
        try:
            key = (str(path), marker)
            sig = (st.st_mtime_ns, st.st_size)
            hit = _FEED_CACHE.get(key)
            if hit is not None and hit[0] == sig:
                ruling = hit[1]
            else:
                if stalls >= _MAX_STALLS:
                    raise TimeoutError("read skipped after repeated stalled reads")
                try:
                    ruling = _read_ruling(path, rel_dir, marker, build, safe_load)
                except _ReadStalled:
                    stalls += 1
                    raise
                _FEED_CACHE[key] = (sig, ruling)
        except Exception as exc:  # one unreadable record never hides the rest
            if isinstance(exc, OSError):
                note_failure()
            problems.append({"id": path.stem, "reason": f"unreadable: {exc}"})
            continue
        if ruling is not None and ruling.id not in taken:
            taken.add(ruling.id)
            rulings.append(ruling)


# memo path -> ((mtime_ns, size), (text-hash pairs, plan pairs)); in-process only.
_CLEARS_CACHE: dict[str, tuple[tuple[int, int], tuple[frozenset[tuple[str, str]], frozenset[tuple[str, str]]]]] = {}
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_NO_CLEARS: tuple[frozenset[tuple[str, str]], frozenset[tuple[str, str]]] = (frozenset(), frozenset())


def normalize_plan_path(plan: str) -> str:
    """A repo-relative plan path in POSIX form with no leading `./`: the key a plan-scoped clearance is stored under."""
    norm = plan.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _memo_clearances(path: Path, safe_load) -> tuple[frozenset[tuple[str, str]], frozenset[tuple[str, str]]]:
    raw = _bounded_read(path, _FM_HEAD_BYTES)
    head = raw.decode("utf-8", errors="ignore" if len(raw) >= _FM_HEAD_BYTES else "strict")
    if "clears:" not in head:
        return _NO_CLEARS
    text = head if len(raw) < _FM_HEAD_BYTES else _bounded_read(path, None).decode("utf-8")
    parts = _split(text)
    fm = safe_load(parts[0]) if parts is not None else None
    entries = fm.get("clears") if isinstance(fm, dict) else None
    pairs: set[tuple[str, str]] = set()
    plan_pairs: set[tuple[str, str]] = set()
    for entry in entries if isinstance(entries, list) else ():
        sha, rid = (entry.get("text_sha256"), entry.get("ruling")) if isinstance(entry, dict) else (None, None)
        if not (isinstance(sha, str) and _SHA256_RE.fullmatch(sha) and isinstance(rid, str) and rid.strip()):
            continue
        plan = entry.get("plan")
        if isinstance(plan, str) and plan.strip():
            plan_pairs.add((normalize_plan_path(plan), rid.strip()))
        else:
            pairs.add((sha, rid.strip()))
    return frozenset(pairs), frozenset(plan_pairs)


def _scan_clearances(worktree_root: Path | str) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    from coordinator_core.frontmatter.yaml_load import safe_load

    d = Path(worktree_root) / APM_DIR
    out: set[tuple[str, str]] = set()
    plan_out: set[tuple[str, str]] = set()
    if not d.is_dir():
        return out, plan_out
    stalls = 0
    for path, st in _md_entries(d, months=True):
        key, sig = str(path), (st.st_mtime_ns, st.st_size)
        hit = _CLEARS_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            out |= hit[1][0]
            plan_out |= hit[1][1]
            continue
        if stalls >= _MAX_STALLS:
            note_failure()
            break
        try:
            found = _memo_clearances(path, safe_load)
        except _ReadStalled:
            stalls += 1
            note_failure()
            continue
        except Exception as exc:  # one unreadable memo never hides the rest
            if isinstance(exc, OSError):
                note_failure()
            continue
        _CLEARS_CACHE[key] = (sig, found)
        out |= found[0]
        plan_out |= found[1]
    return out, plan_out


def line_clearances(worktree_root: Path | str) -> set[tuple[str, str]]:
    """(text sha256, ruling id) pairs the APM recorded as "this exact sentence does not rewrite that ruling".

    Read from `state/apm-rulings/*.md` frontmatter `clears: [{text_sha256, ruling}]`; only files whose
    head holds `clears:` are parsed. An entry carrying `plan` is plan-scoped (see `plan_clearances`) and
    is not in this set. An unreadable memo clears nothing and never raises."""
    return _scan_clearances(worktree_root)[0]


def plan_clearances(worktree_root: Path | str) -> set[tuple[str, str]]:
    """(repo-relative plan path, ruling id) pairs the APM recorded as "this plan does not rewrite that ruling".

    Read from `clears:` entries that carry `plan`; the pair covers every later wording of that plan and
    never another plan. An unreadable memo clears nothing and never raises."""
    return _scan_clearances(worktree_root)[1]


def scan(
    worktree_root: Path | str, *, verbatim_months: int | None = None,
) -> tuple[list[Ruling], list[Refusal]]:
    """Read the register and its feeds; return (rulings sorted by id, per-file problems).

    Sources, first id wins: `state/pm-rulings/*.yaml`; PM-accepted decision records under
    `docs/decisions/` and `coordinator/docs/decisions/` (front matter `status: accepted` plus a
    `## PM verbatim` heading, `authority: PM...`, or a `deciders:` entry ending `(PM)`; a non-PM
    record is skipped); `state/apm-rulings/*.md` carrying `relays_pm_turn:` front matter.
    A malformed file is reported in the second element (id = file stem), never raised
    and never silently dropped. In-process, no subprocess. The compact feed (see
    `upsert_verbatim`) adds its records after the yaml register: the month files under
    `state/pm-rulings/_verbatims/`, then the old `_verbatims.jsonl` while one exists. A malformed
    line is reported with id `<file name>:<line>`. `verbatim_months` keeps only that many newest
    feed months (old-file records count by their own `recorded` month; undated ones are always
    read); None reads all.
    """
    rulings, problems = _register_scan(worktree_root)
    taken = {r.id for r in rulings}
    _verbatim_feed_scan(worktree_root, taken, rulings, problems, verbatim_months)
    for rel_dir in DECISION_DIRS:
        _feed_scan(worktree_root, rel_dir, "decision", _decision_ruling, taken, rulings, problems)
    _feed_scan(worktree_root, APM_DIR, "relays_pm_turn:", _apm_ruling, taken, rulings, problems)
    rulings.sort(key=lambda r: r.id)
    return rulings, problems


def load(worktree_root: Path | str, *, verbatim_months: int | None = None) -> list[Ruling]:
    """Every readable ruling in the register, sorted by id; `verbatim_months` as in `scan`."""
    return scan(worktree_root, verbatim_months=verbatim_months)[0]


VERBATIM_FEED = f"{REGISTER_DIR}/_verbatims.jsonl"
VERBATIM_DIR = f"{REGISTER_DIR}/_verbatims"
SUPERSEDED_FILE = f"{VERBATIM_DIR}/superseded.jsonl"
_UNDATED = "undated"
_MONTH_RE = re.compile(r"\d{4}-(?:0[1-9]|1[0-2])")
_VERBATIM_MAX_BYTES = 8 * 1024 * 1024
_SOURCE_MAX_BYTES = 2 * 1024 * 1024
_BATON_HOPS = 8
_RUN_FILES = ("pm-intent.md", "relayed-ask.md")
_RUN_ROW_RE = re.compile(r"^##[ \t]+(R\d+)\b[^\n]*$", re.MULTILINE)
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_verbatim_lock = threading.Lock()
_VERBATIM_CACHE: dict[str, tuple[tuple[int, int], list[Ruling], list[Refusal]]] = {}


def _parse_verbatim_feed(path: Path) -> tuple[list[Ruling], list[Refusal]]:
    rulings: list[Ruling] = []
    problems: list[Refusal] = []
    with open(path, "rb") as fh:
        data = fh.read(_VERBATIM_MAX_BYTES + 1)
    if len(data) > _VERBATIM_MAX_BYTES:
        return [], [{"id": path.name, "reason": f"unreadable: larger than {_VERBATIM_MAX_BYTES} bytes"}]
    # split on "\n" only: a record's text may hold U+2028, which str.splitlines would break on
    for n, line in enumerate(data.decode("utf-8", errors="replace").split("\n"), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            if not isinstance(rec, dict):
                raise ValueError("record is not a mapping")
            rec.setdefault("status", STATUS_ACCEPTED)
            rulings.append(Ruling.from_dict(rec))
        except Exception as exc:  # one bad line never hides the rest
            problems.append({"id": f"{path.name}:{n}", "reason": f"unreadable: {exc}"})
    return rulings, problems


def _verbatim_file(path: Path, problems: list[Refusal]) -> list[Ruling]:
    """One feed file's records; a stat-signature cache means an unchanged file is never re-parsed."""
    try:
        st = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as exc:
        note_failure()
        problems.append({"id": path.name, "reason": f"unreadable: {exc}"})
        return []
    sig = (st.st_mtime_ns, st.st_size)
    hit = _VERBATIM_CACHE.get(str(path))
    if hit is not None and hit[0] == sig:
        feed, bad = hit[1], hit[2]
    else:
        try:
            feed, bad = _parse_verbatim_feed(path)
        except OSError as exc:
            note_failure()
            problems.append({"id": path.name, "reason": f"unreadable: {exc}"})
            return []
        _VERBATIM_CACHE[str(path)] = (sig, feed, bad)
    problems.extend(bad)
    return feed


def _month_of(recorded: object) -> str:
    m = _MONTH_RE.match(recorded) if isinstance(recorded, str) else None
    return m.group(0) if m else _UNDATED


def _month_files(worktree_root: Path | str) -> dict[str, Path]:
    """{month or "undated": path} of the files under `_verbatims/`."""
    try:
        paths = list((Path(worktree_root) / VERBATIM_DIR).iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return {}
    return {
        p.stem: p for p in paths
        if p.suffix == ".jsonl" and (p.stem == _UNDATED or _MONTH_RE.fullmatch(p.stem))
    }


def _verbatim_feed_scan(
    worktree_root: Path | str, taken: set[str], rulings: list[Ruling], problems: list[Refusal],
    months: int | None,
) -> None:
    """Add the feed's records whose id is not already `taken`: month files first, newest month
    first, then the old single file."""
    # old file before the listing: a concurrent split writes month files, then deletes it
    old_rows = _verbatim_file(Path(worktree_root) / VERBATIM_FEED, problems)
    latest = {r.id: r for r in old_rows}
    try:
        files = _month_files(worktree_root)
    except OSError as exc:
        note_failure()
        problems.append({"id": "_verbatims", "reason": f"unreadable: {exc}"})
        files = {}
    in_months: dict[str, Ruling] = {}
    for month in sorted(files, reverse=True):
        for r in _verbatim_file(files[month], problems):
            in_months.setdefault(r.id, r)
    for rid, r in latest.items():
        if rid not in in_months or not _newer(in_months[rid].recorded, r.recorded):
            in_months[rid] = r
    feed = list(in_months.values())
    if months is not None:
        dated = (set(files) | {_month_of(r.recorded) for r in latest.values()}) - {_UNDATED}
        keep = set(sorted(dated, reverse=True)[: max(months, 0)]) | {_UNDATED}
        feed = [r for r in feed if _month_of(r.recorded) in keep]
    for r in sorted(feed, key=lambda r: _month_of(r.recorded), reverse=True):
        if r.id not in taken:
            taken.add(r.id)
            rulings.append(r)


def _newer(month_recorded: object, old_recorded: object) -> bool:
    """A month-file row beats the old-file row only when its `recorded` is strictly later."""
    return str(month_recorded or "") > str(old_recorded or "")


def _record_of(line: bytes) -> object:
    try:
        return json.loads(line.decode("utf-8"))
    except ValueError:
        return line


def _line_record(line: bytes) -> tuple[str | None, str]:
    """(id, month or "undated") of one raw feed line; (None, "undated") when it does not parse."""
    try:
        rec = json.loads(line.decode("utf-8"))
        rid, month = rec.get("id"), _month_of(rec.get("recorded"))
    except (ValueError, AttributeError):
        return None, _UNDATED
    return (rid if isinstance(rid, str) else None), month


def _feed_lines(path: Path) -> list[bytes]:
    """The non-blank lines of one feed file as bytes; [] when absent. Any other OSError raises, so
    a writer never overwrites a file it could not read."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    return [ln for ln in data.split(b"\n") if ln.strip()]


def _write_lines(path: Path, lines: list[bytes]) -> None:
    from coordinator_core.atomic_replace import atomic_write_bytes

    if lines:
        atomic_write_bytes(path, b"".join(ln + b"\n" for ln in lines))
    else:
        path.unlink(missing_ok=True)
    declare_write(path)


def _move_lines(root: Path, lines: list[bytes]) -> None:
    """Copy old-feed `lines` into their month files. Of two differing rows with one id the month-file
    row stays only when `_newer`; else the later old-file line wins. A losing row is appended to
    `SUPERSEDED_FILE`, which no reader loads."""
    held = {month: _feed_lines(p) for month, p in _month_files(root).items()}
    where: dict[str, tuple[str, bytes]] = {}
    for month, rows in held.items():
        for row in rows:
            rid = _line_record(row)[0]
            if rid is not None:
                where.setdefault(rid, (month, row))
    latest: dict[object, bytes] = {}
    losers: list[bytes] = []
    changed: set[str] = set()
    for line in lines:
        rid = _line_record(line)[0]
        if rid is None:
            latest[line] = line
            continue
        if rid in latest and _record_of(latest[rid]) != _record_of(line):
            losers.append(latest[rid])
        latest[rid] = line
    for rid, line in latest.items():
        month = _line_record(line)[1]
        if rid is line:
            rows = held.setdefault(month, [])
            if line not in rows:
                rows.append(line)
                changed.add(month)
            continue
        if rid in where:
            at, row = where[rid]
            was, new = _record_of(row), _record_of(line)
            if was == new:
                continue
            if _newer(was.get("recorded"), new.get("recorded")):
                losers.append(line)
                continue
            losers.append(row)
            held[at].remove(row)
            changed.add(at)
        held.setdefault(month, []).append(line)
        changed.add(month)
    if losers:
        path = root / SUPERSEDED_FILE
        kept = _feed_lines(path)
        _write_lines(path, kept + [ln for ln in dict.fromkeys(losers) if ln not in kept])
    # Additions first, so a crash between two writes never leaves a row in no file.
    for month in sorted(changed, key=lambda m: not any(ln in held[m] for ln in latest.values())):
        _write_lines(root / VERBATIM_DIR / f"{month}.jsonl", held[month])


def _split_old_feed(root: Path) -> None:
    """Move the old single feed into month files, then delete it. Month files are written first, so
    a crash leaves duplicates (which readers ignore), never a lost record."""
    old = root / VERBATIM_FEED
    if not old.exists():
        return
    lines = _feed_lines(old)
    while True:
        _move_lines(root, lines)
        again = _feed_lines(old)
        if again == lines:
            break
        lines = again
    old.unlink(missing_ok=True)
    declare_write(old)


def _put_record(root: Path, rid: str, month: str, line: bytes) -> None:
    """Replace `rid` in the month file that already holds it, else append it to `month`'s file;
    any further copy of `rid` is dropped."""
    held = {m: _feed_lines(p) for m, p in _month_files(root).items()}
    holders = [m for m in sorted(held) if any(_line_record(r)[0] == rid for r in held[m])]
    target = month if month in holders or not holders else holders[-1]
    for m in sorted({target, *holders}):
        rows = held.get(m, [])
        out: list[bytes] = []
        placed = False
        for row in rows:
            if _line_record(row)[0] != rid:
                out.append(row)
            elif m == target and not placed:
                out.append(line)
                placed = True
        if m == target and not placed:
            out.append(line)
        if out != rows:
            _write_lines(root / VERBATIM_DIR / f"{m}.jsonl", out)


def upsert_verbatim(
    root: Path | str, *, verbatim_id: str, pm_turn: str, text: str, recorded: str,
    scope: Sequence[str] | None = None,
) -> None:
    """Record one PM verbatim in `state/pm-rulings/_verbatims/<YYYY-MM>.jsonl`, the month of
    `recorded` (`undated.jsonl` when it has none), first splitting the old single feed
    `_verbatims.jsonl` into month files if it exists.

    Idempotent: a record with the same `verbatim_id` is replaced in whichever month file holds it,
    and an identical file is not rewritten; each write is an atomic replace, all under one
    cross-process lock. Raises ValueError on a path-unsafe id or an empty `pm_turn` / `text`,
    OSError when a feed file cannot be read or written or the lock is not acquired.
    `scope` lists the tokens that tie the verbatim to a stage's text; left empty it binds by id
    citation and by the citation checks' wording overlap only.
    """
    if not isinstance(verbatim_id, str) or not _ID_RE.fullmatch(verbatim_id):
        raise ValueError("verbatim_id must match [A-Za-z0-9][A-Za-z0-9._-]*")
    if not pm_turn.strip() or not text.strip():
        raise ValueError("pm_turn and text are required")
    from coordinator_core.locked_write import LockTimeout, held_lock

    record = {
        "id": verbatim_id, "pm_turn": pm_turn.strip(), "scope": [s for s in (scope or ()) if s.strip()],
        "text": text, "status": STATUS_ACCEPTED, "recorded": str(recorded),
    }
    line = json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8")
    base = Path(root)
    try:
        with _verbatim_lock, held_lock(base / VERBATIM_FEED, holder_label="rulings.upsert_verbatim"):
            _split_old_feed(base)
            _put_record(base, verbatim_id, _month_of(record["recorded"]), line)
    except LockTimeout as exc:
        raise TimeoutError(str(exc)) from exc


def _read_small(path: Path) -> str | None:
    note_path(path)
    try:
        with open(path, "rb") as fh:
            return fh.read(_SOURCE_MAX_BYTES).decode("utf-8", errors="replace")
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        note_failure()
        return None


def _contained_file(root: Path, rel: str) -> Path | None:
    p = Path(rel)
    if not rel.strip() or p.is_absolute() or ".." in p.parts:
        return None
    full = root / p
    try:
        full.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return None
    if full.is_file():
        return full
    note_path(full)
    return None


def _date_in(name: str) -> str:
    m = _DATE_RE.search(name)
    return m.group(0) if m else ""


def _verbatim_ruling(rid: str, pm_turn: str, text: str, recorded: str) -> Ruling | None:
    if not text.strip():
        return None
    return Ruling(id=rid, pm_turn=pm_turn, scope=(), text=text.strip(), recorded=recorded)


def _sizing_verbatims(rel: str, sizing_text: str) -> tuple[list[Ruling], dict]:
    """(rulings from one sizing's `pm_verbatims` and register rows, the parsed sizing mapping)."""
    from coordinator_core.frontmatter.yaml_load import safe_load

    try:
        doc = safe_load(sizing_text)
    except Exception:  # an unreadable sizing contributes nothing
        return [], {}
    if not isinstance(doc, dict):
        return [], {}
    stem, recorded, out = Path(rel).stem, _date_in(Path(rel).name), []
    for i, entry in enumerate(doc.get("pm_verbatims") or []):
        if isinstance(entry, dict):
            body = entry.get("text") or entry.get("source_text")
            key = entry.get("id") or f"v{i + 1}"
            r = _verbatim_ruling(f"{stem}#{key}", f"{rel} {key}", body if isinstance(body, str) else "", recorded)
            if r is not None:
                out.append(r)
    register = doc.get("requirement_register")
    for row in (register.get("rows") if isinstance(register, dict) else None) or []:
        if isinstance(row, dict) and row.get("status") not in ("waived", "deferred"):
            body = row.get("source_text")
            key = str(row.get("id", ""))
            r = _verbatim_ruling(f"{stem}#{key}", f"{rel} {key}", body if isinstance(body, str) else "", recorded)
            if key and r is not None:
                out.append(r)
    return out, doc


def _baton_chain(root: Path, first: str) -> list[str]:
    """Sizing paths named by up to `_BATON_HOPS` handoffs starting at `first`, following `predecessor:`."""
    from coordinator_core.frontmatter.yaml_load import safe_load

    sizings: list[str] = []
    seen: set[str] = set()
    rel = first
    for _ in range(_BATON_HOPS):
        path = _contained_file(root, rel) if rel and rel not in seen else None
        if path is None:
            break
        seen.add(rel)
        text = _read_small(path)
        parts = _split(text) if text else None
        try:
            fm = safe_load(parts[0]) if parts else None
        except Exception:
            fm = None
        if not isinstance(fm, dict):
            break
        so = fm.get("sizing_object")
        if isinstance(so, str) and so.strip():
            sizings.append(so.strip())
        pred = fm.get("predecessor")
        rel = pred.strip() if isinstance(pred, str) and pred.strip().endswith(".md") else ""
    return sizings


def _run_verbatims(root: Path, run_dir: Path) -> list[Ruling]:
    """Rulings from a run directory's `pm-intent.md`, `relayed-ask.md` and the `## R<n>` rows of
    `requirements.md`."""
    out: list[Ruling] = []
    recorded = _date_in(run_dir.name)
    try:
        rel = run_dir.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return out
    for name in _RUN_FILES:
        text = _read_small(run_dir / name)
        r = _verbatim_ruling(f"{run_dir.name}#{name[:-3]}", f"{rel}/{name}", text or "", recorded)
        if r is not None:
            out.append(r)
    text = _read_small(run_dir / "requirements.md") or ""
    marks = list(_RUN_ROW_RE.finditer(text))
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        body = text[m.end():end]
        nxt = re.search(r"^##[ \t]", body, re.MULTILINE)
        body = body[: nxt.start()] if nxt else body
        quoted = "\n".join(ln.lstrip()[1:].lstrip() for ln in body.splitlines() if ln.lstrip().startswith(">"))
        cut = next((rel_path for rel_path, ids in full_text_pointers(body) if m.group(1) in ids), None)
        if cut is not None:
            note_path(root / cut)
            quoted = read_full_text(root, cut, m.group(1)) or ""
        r =_verbatim_ruling(f"{run_dir.name}#{m.group(1)}", f"{rel}/requirements.md {m.group(1)}", quoted, recorded)
        if r is not None:
            out.append(r)
    return out


def load_with_verbatims(
    root: Path | str, *, sizing_path: Path | None = None, run_dir: Path | None = None,
) -> list[Ruling]:
    """`load(root)` plus the PM verbatims of ONE sizing and ONE run, read directly.

    Reads only the passed `sizing_path` (and, through its `baton:` handoff, up to 8
    `predecessor:` hops' `sizing_object:` sizings) and the run directory's `pm-intent.md`,
    `relayed-ask.md` and `requirements.md`; it never globs `state/sizings/`. Verbatims already
    in the feed or register win on id. In-process, no subprocess.
    """
    base = Path(root)
    rulings = list(load(base))
    taken = {r.id for r in rulings}
    extra: list[Ruling] = []
    if sizing_path is not None:
        sizing = Path(sizing_path)
        sizing = sizing if sizing.is_absolute() else base / sizing
        try:
            rel = sizing.resolve().relative_to(base.resolve()).as_posix()
        except (OSError, ValueError):
            rel = ""
        queue, seen = ([rel] if rel else []), set()
        while queue and len(seen) <= _BATON_HOPS:
            cur = queue.pop(0)
            if cur in seen:
                continue
            seen.add(cur)
            path = _contained_file(base, cur)
            text = _read_small(path) if path else None
            if text is None:
                continue
            found, doc = _sizing_verbatims(cur, text)
            extra.extend(found)
            baton = doc.get("baton")
            if cur == rel and isinstance(baton, str) and baton.strip():
                queue.extend(s for s in _baton_chain(base, baton.strip()) if s not in seen)
    if run_dir is not None:
        extra.extend(_run_verbatims(base, Path(run_dir)))
    for r in extra:
        if r.id not in taken:
            taken.add(r.id)
            rulings.append(r)
    rulings.sort(key=lambda r: r.id)
    return rulings


def append(worktree_root: Path | str, ruling: Ruling) -> dict[str, Any]:
    """Write `ruling` as `<id>.yaml`; return {applied:[id]} or {refused:[{id, reason}]}.

    Refuses (never raises) a malformed or path-unsafe id, a duplicate id, an empty
    pm_turn or text, and a superseded_by naming an id absent from the register.
    """
    rid = ruling.id if isinstance(ruling.id, str) else ""
    reason = _refusal_reason(worktree_root, ruling)
    if reason:
        return {"applied": [], "refused": [{"id": rid, "reason": reason}]}
    import yaml

    from coordinator_core.atomic_replace import atomic_write_bytes

    body = yaml.safe_dump(
        ruling.to_dict(), sort_keys=False, allow_unicode=True, default_flow_style=False
    )
    try:
        atomic_write_bytes(register_dir(worktree_root) / f"{rid}.yaml", body.encode("utf-8"))
    except OSError as exc:
        return {"applied": [], "refused": [{"id": rid, "reason": f"write failed: {exc}"}]}
    return {"applied": [rid], "refused": []}


def supersede(worktree_root: Path | str, rid: str, superseded_by: str, pm_turn: str) -> dict[str, Any]:
    """Flip the register ruling `rid` to superseded by `superseded_by`, in place.

    Returns {applied:[rid], refused:[], pm_turn} or {applied:[], refused:[{id, reason}], pm_turn};
    never raises. Refuses an `rid` with no `state/pm-rulings/<rid>.yaml` file (decision-record, APM
    and verbatim-feed rulings are never shadowed), an absent or non-accepted `superseded_by`,
    `superseded_by == rid`, an already-superseded `rid`, and a blank `pm_turn`. A refusal leaves
    every file untouched; every other field of the ruling is kept.
    """
    rid = rid if isinstance(rid, str) else ""

    def _refuse(reason: str) -> dict[str, Any]:
        return {"applied": [], "refused": [{"id": rid, "reason": reason}], "pm_turn": pm_turn}

    if not isinstance(pm_turn, str) or not pm_turn.strip():
        return _refuse("pm_turn is required")
    if not isinstance(superseded_by, str) or not superseded_by.strip():
        return _refuse("superseded_by is required")
    if not _ID_RE.fullmatch(rid):
        return _refuse("id must match [A-Za-z0-9][A-Za-z0-9._-]* (it names the file)")
    if rid == superseded_by:
        return _refuse("a ruling cannot supersede itself")
    path = register_dir(worktree_root) / f"{rid}.yaml"
    if not path.is_file():
        return _refuse(f"no register file for id {rid!r}; only a state/pm-rulings/<id>.yaml ruling can be superseded")
    by_id = {r.id: r for r in load(worktree_root)}
    target = by_id.get(rid)
    if target is None:
        return _refuse(f"register file for {rid!r} is unreadable")
    successor = by_id.get(superseded_by)
    if successor is None:
        return _refuse(f"superseded_by names absent id {superseded_by!r}")
    if successor.status != STATUS_ACCEPTED:
        return _refuse(f"superseded_by {superseded_by!r} is not an accepted ruling")
    if target.status == STATUS_SUPERSEDED:
        return _refuse(f"ruling {rid!r} is already superseded")
    import dataclasses

    import yaml

    from coordinator_core.atomic_replace import atomic_write_bytes

    updated = dataclasses.replace(target, status=STATUS_SUPERSEDED, superseded_by=superseded_by)
    body = yaml.safe_dump(
        updated.to_dict(), sort_keys=False, allow_unicode=True, default_flow_style=False
    )
    try:
        atomic_write_bytes(path, body.encode("utf-8"))
    except OSError as exc:
        return _refuse(f"write failed: {exc}")
    return {"applied": [rid], "refused": [], "pm_turn": pm_turn}


def _refusal_reason(worktree_root: Path | str, ruling: Ruling) -> str:
    if not isinstance(ruling.id, str) or not _ID_RE.fullmatch(ruling.id):
        return "id must match [A-Za-z0-9][A-Za-z0-9._-]* (it names the file)"
    if not ruling.pm_turn.strip() or not ruling.text.strip():
        return "pm_turn and text are required"
    if ruling.status not in STATUSES:
        return f"status {ruling.status!r} is not accepted or superseded"
    if ruling.status == STATUS_ACCEPTED and ruling.superseded_by is not None:
        return "an accepted ruling cannot name superseded_by"
    existing = {r.id for r in load(worktree_root)}
    if ruling.id in existing or (register_dir(worktree_root) / f"{ruling.id}.yaml").exists():
        return f"duplicate id {ruling.id!r}"
    if ruling.superseded_by is not None and ruling.superseded_by not in existing:
        return f"superseded_by names absent id {ruling.superseded_by!r}"
    return ""
