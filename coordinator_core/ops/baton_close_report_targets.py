"""Done-ness of the plan, sizing, roadmap and goal records that open batons cite.

Each distinct target is read once, header bytes only, `status:` taken by line scan. No YAML
parse, no subprocess, no write. A plan-less baton's AC shas resolve by reading the object store.

Plans are also read plan to baton, from the same one pass over docs/plans that resolves
`plan_id`, plus one pass over archive/specs for plans the stamp archived. Join rules:
docs/plans/2026-10-21-2026-10-21-close-report-reverse-plan-link.md and
docs/plans/2026-10-21-close-report-plan-backlink-sizing-join-cascade-msg-4734e5.md, section Problem.
"""

from __future__ import annotations

import mmap
import os
import re
import struct
from pathlib import Path

from coordinator_core.ops.baton_close_report_contract import (
    AC_LIST_ALL_TICKED,
    AC_LIST_FIELD,
    REVERSE_FIELD_DELIVERABLE,
    REVERSE_FIELD_PREDECESSOR,
    REVERSE_FIELD_SIZING,
    BatonHeader,
    Evidence,
    EvidenceClass,
)
from coordinator_core.ops.baton_close_plan_delivery import PLAN_DONE, PlanDeliveryCache
from coordinator_core.ops.baton_close_report_decide import STATUS_MISSING, STATUS_UNREADABLE
from coordinator_core.ops.baton_close_report_readers import run_claims
from coordinator_core.session.output_tree_layout import flat_rel, is_month_dir, iter_dir_entries, locate
from coordinator_core.session.record_homes import home_dir, record_path

SIZING_DONE = frozenset({"shipped"})
ROADMAP_DONE = frozenset({"shipped"})
# No goal on disk carries a terminal status, so no value is a guess here.
GOAL_DONE: frozenset[str] = frozenset()

# Evidence.target_status is the decide module's STATUS_MISSING for a cited target with no file,
# STATUS_UNREADABLE for a file that exists but cannot be opened (one sentinel set for both
# sides); None means a file read with no status line.

_HEAD_BYTES = 16384
_PLAN_HEAD_BYTES = 4096
_PLAN_KEYS_RE = re.compile(
    r"^(status|plan_id|deliverable_id|sizing_object|predecessor_handoff):[ \t]*(.*)$"
)
_STATUS_RE = re.compile(r"^status:[ \t]*(.*)$")
_PLAN_ID_RE = re.compile(r"^plan_id:[ \t]*(.*)$")
_DELIVERABLE_RE = re.compile(r"^deliverable_id:[ \t]*(.*)$")
_PREDECESSOR_RE = re.compile(r"^predecessor_handoff:[ \t]*(.*)$")
_GOAL_ID_RE = re.compile(r"^id:[ \t]*(.*)$")
_SIZING_OBJECT_RE = re.compile(r"^sizing_object:[ \t]*(.*)$")
_HANDOFFS = Path(home_dir("", "handoffs")).as_posix()
_BODY_BYTES = 262144
_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*)$")
_AC_HEADING_RE = re.compile(r"(?i:acceptance)|\bACs?\b")
_AC_LABEL_RE = re.compile(r"^\W*AC[- ]?\d")
_CHECKBOX_RE = re.compile(r"^[ \t]*[-*][ \t]+\[([ xX])\][ \t]*(.*)$")
# Hex run of 7-40 with at least one digit, so prose like "effaced" is never a sha.
_SHA_TOKEN_RE = re.compile(r"(?<![0-9A-Za-z_./-])(?=[0-9a-f]*\d)[0-9a-f]{7,40}(?![0-9A-Za-z_])")
_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}")
_IDX_V2_HEADER = b"\xfftOc\x00\x00\x00\x02"
_IDX_NAMES_AT = 8 + 256 * 4
_BATON_PATH_RE = re.compile(re.escape(_HANDOFFS) + r"/[^\s\"',()#]+\.md")


def _scalar(raw: str) -> str:
    """Unquote a scalar and drop a trailing ` # comment`."""
    raw = raw.strip()
    if raw[:1] in ("'", '"'):
        end = raw.find(raw[0], 1)
        return raw[1:end] if end > 0 else raw[1:]
    cut = raw.find(" #")
    return (raw[:cut] if cut >= 0 else raw).strip()


def _read_prefix(path: str, nbytes: int) -> bytes:
    """Up to `nbytes` leading bytes of `path` through bare descriptor calls.

    OSError propagates, FileNotFoundError and NotADirectoryError included. Bare descriptor calls
    cost about half of `open()` per file, which the full-plans index pays 1000+ times.
    """
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        return os.read(fd, nbytes)
    finally:
        os.close(fd)


def _head(path: str, nbytes: int) -> list[str] | None:
    """Leading lines of `path` (CRLF-tolerant), or None when the file does not exist.

    Any other OSError propagates: the caller decides what an unreadable file means.
    """
    try:
        data = _read_prefix(path, nbytes)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return data.decode("utf-8", errors="replace").splitlines()


def _head_or_none(path: str, nbytes: int) -> list[str] | None:
    """`_head` for index scans, where an unreadable file is skipped like a missing one."""
    try:
        return _head(path, nbytes)
    except OSError:
        return None


def _plan_frontmatter(path: str) -> list[str] | None:
    """Frontmatter lines of a plan from one open; None when the file is missing or unreadable.

    A fenced plan is read to `_HEAD_BYTES` and cut at its closing fence before any line split,
    so the many plans whose frontmatter outruns `_PLAN_HEAD_BYTES` cost one open, not two. An
    unfenced file keeps the `_PLAN_HEAD_BYTES` window.
    """
    try:
        data = _read_prefix(path, _HEAD_BYTES)
    except OSError:
        return None
    head = data[:_PLAN_HEAD_BYTES]
    eol = head.find(b"\n")
    first = head[:eol] if eol >= 0 else head
    if first.decode("utf-8", errors="replace").strip() != "---":
        return _frontmatter(head.decode("utf-8", errors="replace").splitlines())
    close = _closing_fence(data, len(first) + 1)
    if close >= 0:
        data = data[:close]
    return data.decode("utf-8", errors="replace").splitlines()[1:]


def _closing_fence(data: bytes, start: int) -> int:
    """Offset of the first line from `start` that is only `---` and blanks, or -1."""
    pos = data.find(b"---", start)
    while pos >= 0:
        bol = data.rfind(b"\n", 0, pos) + 1
        eol = data.find(b"\n", pos)
        if eol < 0:
            eol = len(data)
        if not data[bol:pos].strip(b" \t") and not data[pos + 3:eol].strip(b" \t\r"):
            return bol
        pos = data.find(b"---", pos + 3)
    return -1


def _frontmatter(lines: list[str]) -> list[str]:
    """Lines between a leading `---` fence and its close; the whole input when unfenced."""
    if not lines or lines[0].strip() != "---":
        return lines
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return lines[1:i]
    return lines[1:]


def _key_value(lines: list[str], pattern: re.Pattern[str]) -> str | None:
    """First column-zero match of `pattern`; an indented line never matches."""
    for line in lines:
        m = pattern.match(line)
        if m:
            return _scalar(m.group(1))
    return None


def _plan_keys(lines: list[str]) -> dict[str, str]:
    """First column-zero value of each index key in one pass; same result as `_key_value` per key."""
    out: dict[str, str] = {}
    for line in lines:
        m = _PLAN_KEYS_RE.match(line)
        if m and m.group(1) not in out:
            out[m.group(1)] = _scalar(m.group(2))
    return out


def _safe_join(root: str, rel: str) -> str | None:
    """Path under `root` for a repo-relative `rel`, or None when it is absolute or escapes."""
    rel = rel.replace("\\", "/")
    if not rel or rel.startswith("/") or ":" in rel.split("/", 1)[0]:
        return None
    parts = rel.split("/")
    if ".." in parts:
        return None
    return os.path.join(root, *parts)


def _sizing_named_batons(lines) -> set[str]:
    """Batons a sizing names: a column-zero `baton:` value, or a line that is only `- <baton path>`.

    A path inside prose, another mapping value or a quoted `finding:` string is not a naming.
    """
    out: set[str] = set()
    for ln in lines:
        if ln.startswith("baton:"):
            value = _scalar(ln[len("baton:"):])
        else:
            text = ln.strip()
            if not text.startswith("- "):
                continue
            value = _scalar(text[2:])
        value = value.replace("\\", "/")
        if _BATON_PATH_RE.fullmatch(value):
            out.add(value)
    return out


class _Reader:
    def __init__(self, root: str) -> None:
        self.root = root
        self._status: dict[str, tuple[bool, str | None]] = {}
        self._plan_ids: dict[str, str] | None = None
        self._by_deliverable: dict[str, list[str]] = {}
        self._by_predecessor: dict[str, list[str]] = {}
        self._by_sizing: dict[str, list[str]] = {}
        self._live_names: set[str] = set()
        self._live_rel: dict[str, str] = {}
        self._arch_by_deliverable: dict[str, list[str]] = {}
        self._arch_by_predecessor: dict[str, list[str]] = {}
        self._arch_by_sizing: dict[str, list[str]] = {}
        self._sizing_batons: dict[str, list[str]] | None = None
        self._goal_status: dict[str, str | None] | None = None
        self._months: list[str] | None = None
        self._archived_ids: dict[str, str] | None = None

    def status_of(self, rel: str, *, fenced: bool) -> tuple[bool, str | None]:
        """(file exists, status) for `rel`, read once per path."""
        hit = self._status.get(rel)
        if hit is not None:
            return hit
        parts = rel.split("/")
        plan_cite = (
            fenced
            and rel.startswith("docs/plans/")
            and (len(parts) == 3 or (len(parts) == 4 and is_month_dir(parts[2])))
        )
        if plan_cite:
            self._plan_index()
            hit = self._status.get(rel) or self._status.get(self._live_rel.get(parts[-1], ""))
            if hit is not None:
                return hit
        full = _safe_join(self.root, rel)
        try:
            lines = _head(full, _HEAD_BYTES) if full else None
        except OSError:
            result: tuple[bool, str | None] = (True, STATUS_UNREADABLE)
        else:
            if lines is None and plan_cite:
                lines = self._archived_head(parts[-1])
            if lines is None:
                result = (False, None)
            else:
                body = _frontmatter(lines) if fenced else lines
                result = (True, _key_value(body, _STATUS_RE))
        self._status[rel] = result
        return result

    def _archive_months(self) -> list[str]:
        """archive/specs/<yyyy-mm> dirs, newest first, listed once."""
        if self._months is None:
            base = os.path.join(self.root, "archive", "specs")
            try:
                names = sorted(os.listdir(base), reverse=True)
            except OSError:
                names = []
            self._months = [os.path.join(base, n) for n in names]
        return self._months

    def _archived_head(self, name: str) -> list[str] | None:
        """Head lines of docs/plans/`name` after the stamp archived it, or None.

        Runs only after a docs/plans miss; one open per month dir, stops at the first hit.
        """
        for month in self._archive_months():
            try:
                lines = _head(os.path.join(month, name), _HEAD_BYTES)
            except OSError:
                continue
            if lines is not None:
                return lines
        return None

    def _archive_index(self) -> dict[str, str]:
        """One pass over archive/specs/<yyyy-mm>/*.md, at most once per op.

        Fills the archived plan_id map and the archived deliverable / predecessor / sizing
        reverse maps. A basename present in docs/plans contributes no reverse entry, so a plan
        is never counted twice; the newest month wins a basename archived twice. `_status` is
        seeded from the archived header, keyed by the docs/plans rel.
        """
        if self._archived_ids is not None:
            return self._archived_ids
        self._plan_index()
        self._archived_ids = ids = {}
        seen: set[str] = set()
        for month in self._archive_months():
            try:
                names = sorted(os.listdir(month))
            except OSError:
                continue
            for name in names:
                if not name.endswith(".md"):
                    continue
                fm = _plan_frontmatter(os.path.join(month, name))
                if fm is None:
                    continue
                keys = _plan_keys(fm)
                rel = "docs/plans/" + name
                pid = keys.get("plan_id")
                if pid:
                    ids.setdefault(pid, rel)
                if name in self._live_names or name in seen:
                    continue
                seen.add(name)
                self._status.setdefault(rel, (True, keys.get("status")))
                did = keys.get("deliverable_id")
                if did:
                    self._arch_by_deliverable.setdefault(did, []).append(rel)
                szo = keys.get("sizing_object")
                if szo:
                    self._arch_by_sizing.setdefault(flat_rel(szo), []).append(rel)
                pre = keys.get("predecessor_handoff")
                if pre:
                    self._arch_by_predecessor.setdefault(flat_rel(pre), []).append(rel)
        return ids

    def _archived_plan_id(self, plan_id: str) -> str | None:
        """docs/plans rel of the archived plan carrying `plan_id`."""
        return self._archive_index().get(plan_id)

    def _plan_index(self) -> None:
        """One pass over docs/plans and its month folders: plan_id, status, deliverable_id, predecessor_handoff.

        Each file is opened once; `_status` is seeded so a forward cite of the same plan is
        not reread.
        """
        if self._plan_ids is not None:
            return
        self._plan_ids = {}
        plans = os.path.join(self.root, "docs", "plans")
        for path in iter_dir_entries(plans, ".md"):
            name = path.name
            fm = _plan_frontmatter(str(path))
            if fm is None:
                continue
            rel = "docs/plans/" + path.relative_to(plans).as_posix()
            self._live_names.add(name)
            self._live_rel.setdefault(name, rel)
            keys = _plan_keys(fm)
            self._status.setdefault(rel, (True, keys.get("status")))
            pid = keys.get("plan_id")
            if pid:
                self._plan_ids.setdefault(pid, rel)
            did = keys.get("deliverable_id")
            if did:
                self._by_deliverable.setdefault(did, []).append(rel)
            szo = keys.get("sizing_object")
            if szo:
                self._by_sizing.setdefault(flat_rel(szo), []).append(rel)
            pre = keys.get("predecessor_handoff")
            if pre:
                self._by_predecessor.setdefault(flat_rel(pre), []).append(rel)

    def plan_path_for_id(self, plan_id: str) -> str | None:
        self._plan_index()
        assert self._plan_ids is not None
        return self._plan_ids.get(plan_id) or self._archived_plan_id(plan_id)

    def plans_for_deliverable(self, deliverable_id: str) -> list[str]:
        self._archive_index()
        return self._by_deliverable.get(deliverable_id, []) + self._arch_by_deliverable.get(deliverable_id, [])

    def plans_for_predecessor(self, baton_rel: str) -> list[str]:
        self._archive_index()
        key = flat_rel(baton_rel)
        return self._by_predecessor.get(key, []) + self._arch_by_predecessor.get(key, [])

    def sizing_hop(self, baton_rel: str) -> list[tuple[str, str]]:
        """(sizing rel, plan rel) pairs for sizings that name `baton_rel` and have a producing plan.

        Only sizings some plan, live or archived, cites as `sizing_object` are read (head bytes,
        once each). A sizing names a baton only by `_sizing_named_batons`; a baton named by more
        than one such sizing yields nothing.
        """
        self._archive_index()
        if self._sizing_batons is None:
            self._sizing_batons = {}
            for szo in dict.fromkeys([*self._by_sizing, *self._arch_by_sizing]):
                full = _safe_join(self.root, locate(self.root, szo))
                lines = _head_or_none(full, _HEAD_BYTES) if full else None
                for b in {flat_rel(b) for b in _sizing_named_batons(lines or ())}:
                    self._sizing_batons.setdefault(b, []).append(szo)
        sizings = self._sizing_batons.get(flat_rel(baton_rel), [])
        if len(sizings) != 1:
            return []
        szo = sizings[0]
        return [(szo, p) for p in self._by_sizing.get(szo, []) + self._arch_by_sizing.get(szo, [])]

    def goal_status(self, goal_id: str) -> tuple[str, str | None] | None:
        """(goal file rel path, status) for a goal id, or None when no goal file carries it."""
        if self._goal_status is None:
            self._goal_status = {}
            self._goal_paths: dict[str, str] = {}
            gdir = home_dir(self.root, "goals")
            try:
                names = sorted(os.listdir(gdir))
            except OSError:
                names = []
            for name in names:
                if not name.endswith((".yaml", ".yml")):
                    continue
                lines = _head_or_none(os.path.join(gdir, name), _HEAD_BYTES)
                if lines is None:
                    continue
                gid = _key_value(lines, _GOAL_ID_RE)
                if gid:
                    self._goal_status[gid] = _key_value(lines, _STATUS_RE)
                    self._goal_paths[gid] = Path(record_path("", "goals", name)).as_posix()
        if goal_id not in self._goal_status:
            return None
        return self._goal_paths[goal_id], self._goal_status[goal_id]


def _item(cls: EvidenceClass, field: str, path: str, exists: bool, status: str | None,
          done_set: frozenset[str]) -> Evidence:
    shown = status if exists else STATUS_MISSING  # exists + STATUS_UNREADABLE passes through
    return {
        "class": cls.value,
        "field": field,
        "target_path": path,
        "target_status": shown,
        "done": exists and status is not None and status in done_set,
    }


def _path_item(rd: _Reader, cls: EvidenceClass, field: str, rel: str, fenced: bool,
               done_set: frozenset[str]) -> Evidence:
    rel = rel.replace("\\", "/")
    exists, status = rd.status_of(rel, fenced=fenced)
    return _item(cls, field, rel, exists, status, done_set)


def _plan_item(rd: _Reader, cache: PlanDeliveryCache, field: str, rel: str) -> Evidence:
    """PLAN item: done only for a delivered plan; `ship_ref` is its last coded commit."""
    item = _path_item(rd, EvidenceClass.PLAN, field, rel, True, PLAN_DONE)
    item["ship_ref"] = None
    if item["done"]:
        delivery = cache.get(item["target_path"])
        if delivery is None or not delivery.delivered:
            item["done"] = False
        else:
            item["ship_ref"] = delivery.ship_ref
    return item


def target_evidence(worktree_root: str, headers: dict[str, BatonHeader]) -> dict[str, list[Evidence]]:
    """Evidence items per baton rel path; batons citing nothing are absent from the result.

    A cited target with no file reads `target_status == STATUS_MISSING`; a file that exists but
    cannot be opened reads `STATUS_UNREADABLE`; a file read with no top-level `status:` line
    reads `None`. None of the three is done.
    """
    rd = _Reader(worktree_root)
    cache = PlanDeliveryCache(worktree_root)
    out: dict[str, list[Evidence]] = {}
    carriers: dict[str, int] = {}
    for h in headers.values():
        d = h.get("deliverable_id")
        if d:
            carriers[d] = carriers.get(d, 0) + 1
    runs = run_claims(worktree_root, headers, cache)
    candidates: dict[str, list[list[str]]] = {}
    for rel, h in headers.items():
        items: list[Evidence] = []
        gp = h.get("governing_plan")
        if gp:
            items.append(_plan_item(rd, cache, "governing_plan", gp))
        pid = h.get("origin_plan_id")
        if pid:
            path = rd.plan_path_for_id(pid)
            if path is None:
                missing = _item(EvidenceClass.PLAN, "origin_plan_id", pid, False, None, PLAN_DONE)
                missing["ship_ref"] = None
                items.append(missing)
            elif not (gp and gp.replace("\\", "/") == path):
                items.append(_plan_item(rd, cache, "origin_plan_id", path))
        so = h.get("sizing_object")
        if so:
            items.append(_path_item(rd, EvidenceClass.SIZING, "sizing_object", so, False, SIZING_DONE))
        rid = h.get("roadmap_id")
        if rid:
            ov = Path(home_dir("", "roadmap"), rid, "OVERVIEW.md").as_posix()
            if "/" in rid or "\\" in rid or ".." in rid:
                items.append(_item(EvidenceClass.ROADMAP, "roadmap_id", ov, False, None, ROADMAP_DONE))
            else:
                items.append(_path_item(rd, EvidenceClass.ROADMAP, "roadmap_id", ov, True, ROADMAP_DONE))
        for gid in h.get("origin_goal_id") or []:
            found = rd.goal_status(gid)
            if found is None:
                items.append(_item(EvidenceClass.GOAL, "origin_goal_id", gid, False, None, GOAL_DONE))
            else:
                items.append(_item(EvidenceClass.GOAL, "origin_goal_id", found[0], True, found[1], GOAL_DONE))
        seen = {it["target_path"] for it in items}
        did = h.get("deliverable_id")
        if did and carriers.get(did, 0) == 1:
            for p in rd.plans_for_deliverable(did):
                if p not in seen:
                    seen.add(p)
                    items.append(_plan_item(rd, cache, REVERSE_FIELD_DELIVERABLE, p))
        brel = rel.replace("\\", "/")
        for p in rd.plans_for_predecessor(brel):
            if p not in seen:
                seen.add(p)
                items.append(_plan_item(rd, cache, REVERSE_FIELD_PREDECESSOR, p))
        for _sz, p in rd.sizing_hop(brel):
            if p not in seen:
                seen.add(p)
                items.append(_plan_item(rd, cache, REVERSE_FIELD_SIZING, p))
        for it in runs.get(rel, ()):
            if it["target_path"] not in seen:
                seen.add(it["target_path"])
                items.append(it)
        if items:
            out[rel] = items
        else:
            cited = _ac_citations(worktree_root, rel)
            if cited:
                candidates[rel] = cited
    if candidates:
        resolved = _resolve_commits(worktree_root, {t for c in candidates.values() for ln in c for t in ln})
        for rel, cited in candidates.items():
            item = _ac_list_item(rel, cited, resolved)
            if item is not None:
                out[rel] = [item]
    return out


def _ac_citations(root: str, rel: str) -> list[list[str]]:
    """Sha-like tokens per AC line of a baton whose whole AC list is ticked, else [].

    The AC list is the checkboxes under an `Acceptance`/`AC` heading, else the checkboxes whose
    text starts `AC-<n>`. One unticked or token-less line, or no list at all, yields [].
    """
    full = _safe_join(root, rel)
    try:
        data = _read_prefix(full, _BODY_BYTES) if full else b""
    except OSError:
        return []
    if b"[x]" not in data and b"[X]" not in data:
        return []
    section: list[tuple[bool, str]] = []
    labelled: list[tuple[bool, str]] = []
    lines = data.decode("utf-8", errors="replace").splitlines()
    start = 0
    if lines and lines[0].strip() == "---":
        start = next((i + 1 for i in range(1, len(lines)) if lines[i].strip() == "---"), 0)
    level: int | None = None
    fenced = False
    for line in lines[start:]:
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced:
            continue
        h = _HEADING_RE.match(line)
        if h:
            depth = len(h.group(1))
            if level is not None and depth <= level:
                level = None
            if level is None and _AC_HEADING_RE.search(h.group(2)):
                level = depth
            continue
        box = _CHECKBOX_RE.match(line)
        if not box:
            continue
        entry = (box.group(1) != " ", box.group(2))
        if level is not None:
            section.append(entry)
        elif _AC_LABEL_RE.match(box.group(2)):
            labelled.append(entry)
    acs = section or labelled
    if not acs or not all(ticked for ticked, _ in acs):
        return []
    cited = [_SHA_TOKEN_RE.findall(text) for _, text in acs]
    return cited if all(cited) else []


def _object_dirs(root: str) -> list[Path]:
    """The object directory of `root`'s repo, following a worktree `.git` file to its common dir."""
    git = Path(root) / ".git"
    try:
        if git.is_file():
            text = git.read_text(encoding="utf-8").strip()
            if not text.startswith("gitdir:"):
                return []
            git = (Path(root) / text[7:].strip()).resolve()
            common = git / "commondir"
            if common.is_file():
                git = (git / common.read_text(encoding="utf-8").strip()).resolve()
        objects = git / "objects"
        return [objects] if objects.is_dir() else []
    except OSError:
        return []


def _packed_matches(idx: Path, prefix: str) -> set[str]:
    """Full shas starting `prefix` in one v2 pack `.idx`; a malformed or unreadable index yields none."""
    found: set[str] = set()
    try:
        with open(idx, "rb") as fh:
            data = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
    except (OSError, ValueError):
        return found
    try:
        if data[:8] != _IDX_V2_HEADER or len(data) < _IDX_NAMES_AT:
            return found
        count = struct.unpack_from(">I", data, 8 + 255 * 4)[0]
        target = bytes.fromhex(prefix.ljust(40, "0"))
        first = target[0]
        lo = struct.unpack_from(">I", data, 8 + (first - 1) * 4)[0] if first else 0
        hi = struct.unpack_from(">I", data, 8 + first * 4)[0]
        while lo < hi:
            mid = (lo + hi) // 2
            if data[_IDX_NAMES_AT + mid * 20:_IDX_NAMES_AT + mid * 20 + 20] < target:
                lo = mid + 1
            else:
                hi = mid
        while lo < count and len(found) < 2:
            sha = bytes(data[_IDX_NAMES_AT + lo * 20:_IDX_NAMES_AT + lo * 20 + 20]).hex()
            if not sha.startswith(prefix):
                break
            found.add(sha)
            lo += 1
    except (struct.error, ValueError):
        return set()
    finally:
        data.close()
    return found


def _resolve_commits(root: str, tokens: set[str]) -> dict[str, str]:
    """Full sha per token that names exactly one object in the repo's loose or pack store.

    Reads the object directory and pack indexes directly, so no process is spawned. The object
    type is not read: an AC cites commits, and an unresolvable or ambiguous token is not evidence.
    """
    dirs = _object_dirs(root)
    if not dirs:
        return {}
    packs = [i for d in dirs for i in sorted((d / "pack").glob("pack-*.idx"))] if dirs else []
    out: dict[str, str] = {}
    for tok in sorted(tokens):
        found: set[str] = set()
        for d in dirs:
            try:
                found.update(tok[:2] + n for n in os.listdir(d / tok[:2]) if (tok[:2] + n).startswith(tok))
            except OSError:
                pass
        for idx in packs:
            found |= _packed_matches(idx, tok)
        if len(found) == 1:
            (full,) = found
            if _FULL_SHA_RE.fullmatch(full):
                out[tok] = full
    return out


def _ac_list_item(rel: str, cited: list[list[str]], resolved: dict[str, str]) -> Evidence | None:
    """Done AC_LIST item when every AC line cites a resolving commit; `ship_ref` is the last one cited."""
    ship_ref = None
    for tokens in cited:
        hits = [resolved[t] for t in tokens if t in resolved]
        if not hits:
            return None
        ship_ref = hits[-1]
    return {
        "class": EvidenceClass.AC_LIST.value,
        "field": AC_LIST_FIELD,
        "target_path": rel,
        "target_status": AC_LIST_ALL_TICKED,
        "done": True,
        "ship_ref": ship_ref,
    }
