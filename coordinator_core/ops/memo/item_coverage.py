"""
coordinator_core.ops.memo.item_coverage — which items a memo asks for, which a
plan covers, and the on-memo record of what runs have covered so far.

``record_coverage`` writes ``covered_items``, ``outstanding_items`` and
``covered_by`` in one ``locked_rmw`` and never touches ``status``. Labels compare
after trimming, whitespace folding and casefolding.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import yaml

from coordinator_core.frontmatter.primitives import (
    insert_fm_field_raw,
    read_fm_field,
    read_fm_field_unquoted,
    rebuild,
    replace_fm_field_raw,
    split_frontmatter,
)
from coordinator_core.frontmatter.schema_validate import format_validation_errors
from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw
from coordinator_core.ops.memo_transition import (
    _commit_terminal_write,
    _containment_check,
    _count_status_keys,
    _err,
    _normalize_oversize_summary,
    _ok,
    _refuse_on_default_branch,
    _resume_probe_and_commit,
    _untracked_refusal,
    _validate_memo_fm,
)

_RECORDABLE_STATUSES = ("open", "delivered", "in_progress")
_COVERAGE_KEYS = ("covered", "open", "not_asks")
_RECORD_FIELDS = ("covered_items", "outstanding_items", "covered_by")
_TABLE_HEADERS = frozenset({"id", "#", "item", "ref"})

_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^#{1,6}[ \t]+(.*)$")
_BULLET_RE = re.compile(r"^[-*+][ \t]+(?:\[[ xX]\][ \t]+)?(.*)$")
_NUMBERED_RE = re.compile(r"^(\d{1,9})[.)](?:[ \t]+|$)")
_ITEM_ID_RE = re.compile(r"^[*_`~\[]*([A-Z]{1,4}-?\d+)(?![\w-]|\.\d)")
_DELIMITER_ROW_RE = re.compile(r"^[ \t]*\|?[ \t]*:?-+:?[ \t]*(\|[ \t]*:?-*:?[ \t]*)*$")
_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")


@dataclass(frozen=True)
class Coverage:
    """A plan's ``source_memo_items`` declaration."""

    covered: tuple[str, ...] = ()
    open: tuple[str, ...] = ()
    not_asks: tuple[str, ...] = ()


def _fold(label: str) -> str:
    return " ".join(label.split())


def _key(label: str) -> str:
    return _fold(label).casefold()


def _dedupe(labels: Iterable[str]) -> tuple[str, ...]:
    seen: dict[str, str] = {}
    for label in labels:
        seen.setdefault(_key(label), _fold(label))
    return tuple(seen.values())


def _unfenced_lines(body: str) -> list[str]:
    out: list[str] = []
    fence = ""
    for line in body.replace("\r\n", "\n").split("\n"):
        m = _FENCE_RE.match(line)
        if fence:
            if m and m.group(1).startswith(fence) and not m.group(2).strip():
                fence = ""
            out.append("")
        elif m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            fence = m.group(1)
            out.append("")
        else:
            out.append(line)
    return out


def _cells(line: str) -> list[str]:
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    return [c.strip() for c in re.split(r"(?<!\\)\|", text)]


def _plain_cell(cell: str) -> str:
    return _fold(_LINK_RE.sub(r"\1", cell).strip("*_`~ "))


def memo_items(body: str) -> tuple[str, ...]:
    """The items a memo body asks for, in reading order, outside code fences.

    Table rows under an ``id``/``#``/``item``/``ref`` header, headings and
    top-level bullets that start with an id, and top-level numbered entries when
    the memo has two or more, in one list or across sections. A repeated number
    is suffixed (``1.2``).
    """
    lines = _unfenced_lines(body)
    found: list[tuple[int, str]] = []
    numbered: list[list[tuple[int, int]]] = []
    interrupted = True
    previous_blank = True
    in_table = False
    table_col_wanted = False

    for i, line in enumerate(lines):
        blank = not line.strip()
        if in_table:
            if not blank and "|" in line:
                if table_col_wanted and not _DELIMITER_ROW_RE.match(line):
                    cell = _plain_cell(_cells(line)[0])
                    if cell:
                        found.append((i, cell))
                previous_blank = False
                continue
            in_table = False

        if blank:
            previous_blank = True
            continue

        following = lines[i + 1] if i + 1 < len(lines) else ""
        if "|" in line and "|" in following and _DELIMITER_ROW_RE.match(following):
            in_table = True
            table_col_wanted = _plain_cell(_cells(line)[0]).casefold() in _TABLE_HEADERS
            interrupted = True
            previous_blank = False
            continue

        number = _NUMBERED_RE.match(line)
        heading = _HEADING_RE.match(line)
        bullet = _BULLET_RE.match(line)
        if number:
            value = int(number.group(1))
            if not numbered or (interrupted and value <= numbered[-1][-1][1]):
                numbered.append([])
            numbered[-1].append((i, value))
            interrupted = False
        elif heading or bullet:
            item = _ITEM_ID_RE.match((heading or bullet).group(1))
            if item:
                found.append((i, item.group(1)))
            interrupted = True
        elif previous_blank and not line[0].isspace():
            interrupted = True
        previous_blank = False

    if sum(len(group) for group in numbered) >= 2:
        found.extend((i, str(value)) for group in numbered for i, value in group)

    occurrences: dict[str, int] = {}
    labels: list[str] = []
    for _, label in sorted(found, key=lambda pair: pair[0]):
        if label.isdigit():
            occurrences[label] = occurrences.get(label, 0) + 1
            if occurrences[label] > 1:
                label = f"{label}.{occurrences[label]}"
        labels.append(label)
    return _dedupe(labels)


def _labels(value: object, name: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError(f"source_memo_items: {name} must be a list")
    out: list[str] = []
    for label in value:
        if isinstance(label, bool) or not isinstance(label, (str, int)):
            raise ValueError(f"source_memo_items: {name} label {label!r} is not a string or an int (quote it)")
        text = str(label)
        if not text.strip() or len(text.strip().splitlines()) > 1:
            raise ValueError(f"source_memo_items: {name} label {label!r} must be non-empty and single-line")
        out.append(text)
    return _dedupe(out)


def _yaml_mapping(fm_text: str, what: str) -> dict:
    try:
        parsed = yaml.safe_load(fm_text)
    except yaml.YAMLError as exc:
        raise ValueError(f"{what} frontmatter is not valid YAML: {exc}") from exc
    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        raise ValueError(f"{what} frontmatter is not a mapping")
    return parsed


def plan_coverage(plan_text: str) -> Coverage | None:
    """The plan's ``source_memo_items``; None when absent, ValueError when malformed."""
    split = split_frontmatter(plan_text)
    if split is None:
        return None
    front = _yaml_mapping(split.fm_text, "plan")
    if "source_memo_items" not in front:
        return None
    declared = front["source_memo_items"]
    if isinstance(declared, list):
        return Coverage(covered=_labels(declared, "covered"))
    if not isinstance(declared, dict):
        raise ValueError("source_memo_items must be a list or a covered/open/not_asks mapping")
    unknown = [k for k in declared if k not in _COVERAGE_KEYS]
    if unknown:
        raise ValueError(f"source_memo_items: unknown key(s) {unknown!r}")
    lists = {k: _labels(declared.get(k, []), k) for k in _COVERAGE_KEYS}
    seen: set[str] = set()
    for name, labels in lists.items():
        keys = {_key(label) for label in labels}
        if seen & keys:
            raise ValueError(f"source_memo_items: {name} repeats a label from another list: {sorted(seen & keys)}")
        seen |= keys
    return Coverage(**lists)


def _memo_parts(memo_text: str) -> tuple[dict, str]:
    split = split_frontmatter(memo_text)
    if split is None:
        return {}, memo_text
    return _yaml_mapping(split.fm_text, "memo"), split.body_with_leading_newline


def _recorded(front: dict, field: str) -> list[str]:
    value = front.get(field)
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"memo field {field} is not a list")
    return [str(v) for v in value]


def outstanding(memo_text: str, coverage: Coverage | None) -> tuple[str, ...]:
    """Items still owed: asked or recorded or declared open, less covered and not-asks.

    Raises ValueError when the memo's frontmatter or recorded lists are unreadable.
    """
    coverage = coverage or Coverage()
    front, body = _memo_parts(memo_text)
    asked = [*memo_items(body), *_recorded(front, "outstanding_items"), *coverage.open]
    done = {
        _key(label)
        for label in (*_recorded(front, "covered_items"), *coverage.covered, *coverage.not_asks)
    }
    return tuple(label for label in _dedupe(asked) if _key(label) not in done)


def needs_declaration(memo_text: str) -> bool:
    """True when an undeclared run may not resolve the memo: two or more items, or recorded coverage."""
    front, body = _memo_parts(memo_text)
    return len(memo_items(body)) >= 2 or any(front.get(field) for field in _RECORD_FIELDS)


def _flow_list(values: Iterable[str]) -> str:
    # `#` is escaped so a later rewrite of the line cannot read it as a trailing comment.
    return json.dumps(list(values), ensure_ascii=False).replace("#", "\\u0023")


def _with_outstanding(reply: dict, items: tuple[str, ...]) -> dict:
    if reply.get("exit_code") == 0:
        reply["outstanding"] = list(items)
    return reply


def record_coverage(memo_path: Path | str, coverage: Coverage, run_id: str, sha: str) -> dict:
    """Record what run ``run_id`` covered on the memo, and commit it; ``status`` is untouched.

    ``memo_path`` is absolute. Returns ``{"exit_code", "applied", "message" | "error",
    "commit_sha"?, "outstanding"}``; ``outstanding`` is present only on success and is
    computed under the write lock. A repeat by the same run id writes nothing new.
    An empty ``covered`` records nothing.
    """
    memo = str(memo_path)
    if not run_id.strip():
        return _err("memo.cover: run_id is required")

    refusal = _refuse_on_default_branch(memo, None)
    if refusal is not None:
        return refusal
    try:
        path, git_root = _containment_check(memo)
    except ValueError as exc:
        return _err(str(exc))
    except subprocess.TimeoutExpired:
        return _err(f"memo.cover: containment check timed out for {memo!r}")
    if not path.is_file():
        return _err(f"memo not found: {path}")
    refusal = _untracked_refusal(path, git_root)
    if refusal is not None:
        return refusal

    left: list[tuple[str, ...]] = [()]
    repeat = [False]

    def _mutate(old_text: str) -> str:
        split = split_frontmatter(old_text)
        if split is None:
            raise MutateAbort(f"no parseable YAML frontmatter in {memo}")
        dup = _count_status_keys(split.fm_text)
        if dup >= 2:
            raise MutateAbort(f"memo has {dup} status: keys — hand-collapse the duplicate before retrying")
        status = read_fm_field_unquoted(split.fm_text, "status")
        if status not in _RECORDABLE_STATUSES:
            raise MutateAbort(
                f'unexpected current status "{status or "(missing)"}" for cover — '
                f"expected one of {', '.join(_RECORDABLE_STATUSES)}"
            )
        try:
            front = _yaml_mapping(split.fm_text, "memo")
            left[0] = outstanding(old_text, coverage)
            covered = _recorded(front, "covered_items")
            runs = _recorded(front, "covered_by")
        except ValueError as exc:
            raise MutateAbort(str(exc)) from exc

        if any(f": run {run_id} at " in entry for entry in runs):
            repeat[0] = True
            return old_text
        if not coverage.covered:
            return old_text

        values = {
            "covered_items": _dedupe([*covered, *coverage.covered]),
            "outstanding_items": left[0],
            "covered_by": [*runs, f"{', '.join(coverage.covered)}: run {run_id} at {sha}"],
        }
        fm_text = split.fm_text
        for field, items in values.items():
            write = insert_fm_field_raw if read_fm_field(fm_text, field) is None else replace_fm_field_raw
            fm_text = write(fm_text, field, _flow_list(items))

        fm_text = _normalize_oversize_summary(fm_text, memo)
        errors = _validate_memo_fm(fm_text)
        if errors:
            raise MutateAbort(f"memo cross-field validation failed: {format_validation_errors(errors)}")
        return rebuild(split, fm_text)

    try:
        new_text = locked_rmw(path, _mutate, repo_root=git_root)
    except MutateAbort as exc:
        return _err(str(exc.args[0]) if exc.args else "memo.cover: unknown mutation error")
    except LockTimeout as exc:
        return _err(str(exc))
    except FileNotFoundError:
        return _err(f"memo not found: {path}")

    if repeat[0]:
        message = f"{memo} already records run {run_id} — no-op"
        resumed = _resume_probe_and_commit(path, git_root, "cover", new_text, message)
        return _with_outstanding(resumed or _ok(False, message), left[0])
    if not coverage.covered:
        return _with_outstanding(_ok(False, f"run {run_id} covers no item of {memo} — nothing recorded"), left[0])

    commit_sha, commit_error = _commit_terminal_write(path, git_root, "cover", new_text)
    if commit_error is not None:
        return _err(commit_error)
    return _with_outstanding(_ok(True, f"recorded coverage on {memo}", commit_sha=commit_sha), left[0])
