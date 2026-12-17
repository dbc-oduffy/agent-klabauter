"""
coordinator_core.ops.dispatch_emit.run_end_validation -- the run-end ``validation`` block.

Purpose: one builder for the block every run-end text carries (close block, ask return, workflow
notice): the EM's duty to confirm the stated task succeeded, the stated task, the exit criterion,
what the run recorded as run and what it did not check; plus one bounded line rendering it.

Negative-spec:
  - No git, no subprocess, no heavy import: yaml loads on first use; the close block has an 80ms
    cold-import bar.
  - Never says the run succeeded; the duty names the stated task, not the run.
  - A missing task, criterion or evidence reads ``not held`` / ``nothing recorded``, never an
    empty value that looks clean.
  - No string carries an absolute, drive-lettered or backslashed path; every field and the line are bounded.
"""

from __future__ import annotations

import os
from typing import Any, Iterable, Mapping, Optional, Union

from coordinator_core.ops.dispatch_emit.run_close import check_path_hygiene, scrub_detail
from coordinator_core.ops.sizing_acceptance import lacks_human_acceptance

EM_DUTY = "Confirm from the evidence that the stated task succeeded; the run ending does not establish it."
NOT_HELD = "not held"
PATH_WITHHELD = "<path withheld>"
NOTHING_RAN = "nothing recorded as run"
NOTHING_UNCHECKED = "nothing recorded as not checked"
UNACCEPTED = " [unaccepted]"
KEYS: tuple[str, ...] = ("em_duty", "stated_task", "exit_criterion", "ran", "not_checked")

TEXT_CAP = 300
ITEM_CAP = 80
MAX_ITEMS = 6
LINE_CAP = 1900

LANDED_PREFIX = "landed "
LANDED_LINE = "landed {sha}; verified by {targets} ({status}, {tests_run} run)"
LANDED_NO_TEST_IDS = "landed {sha}; verified by: no test ids recorded"
LANDED_DELIVERABLES = "; deliverables: {paths}"
LANDED_NO_SHA = "sha not recorded"
LANDED_LINE_CAP = 240
#: invariant: a landed line is exempt from ITEM_CAP (its clip would cut the sha's tail and the test ids); `_RUN_END_VALIDATION_JS` hardcodes the prefix and this cap.

_CHUNK = 120


def landed_line(
    sha: object, targets: Iterable[object], status: object, tests_run: object, deliverables: Iterable[object] = (),
) -> str:
    """The one run-end line naming the landed commit and the tests that verified it, at most ``LANDED_LINE_CAP`` characters.

    *sha* is kept whole (never clipped); *targets* are the scoped test targets the test leg ran, joined by ``, `` and cut
    to ``+N more`` when the line would pass the cap. No target reads ``LANDED_NO_TEST_IDS``; the line never omits the clause.
    *deliverables* are the ask-named paths the commit wrote; when present they close the line as ``; deliverables: <paths>``
    and are kept whole while the targets give way first.
    """
    full = str(sha).strip() if sha else ""
    full = full or LANDED_NO_SHA
    names = list(dict.fromkeys(str(t).strip() for t in targets if str(t).strip()))
    paths = list(dict.fromkeys(str(d).strip() for d in deliverables if str(d).strip()))

    def render(shown: str, tail: str) -> str:
        if shown is None:
            return LANDED_NO_TEST_IDS.format(sha=full) + tail
        count = "?" if tests_run is None else str(tests_run)
        return LANDED_LINE.format(sha=full, targets=shown, status=status or "unknown", tests_run=count) + tail

    def tails() -> Iterable[str]:
        for keep in range(len(paths), 0, -1):
            extra = f", +{len(paths) - keep} more" if keep < len(paths) else ""
            yield LANDED_DELIVERABLES.format(paths=", ".join(paths[:keep]) + extra)
        if paths:
            yield LANDED_DELIVERABLES.format(paths=f"+{len(paths)} more")
        else:
            yield ""

    def shows() -> Iterable[Optional[str]]:
        if not names:
            yield None
            return
        for keep in range(len(names), 0, -1):
            yield ", ".join(names[:keep]) + (f", +{len(names) - keep} more" if keep < len(names) else "")
        yield f"+{len(names)} more"

    last = ""
    for tail in tails():
        for shown in shows():
            last = render(shown, tail)
            if len(last) <= LANDED_LINE_CAP:
                return last
    return last


def _bounded(text: object, cap: int, root: Optional[Union[str, os.PathLike]] = None) -> str:
    """*text* with whitespace collapsed, paths made hygienic and the length held to *cap*."""
    words = str(text).split()
    chunks: list[str] = []
    group: list[str] = []
    size = 0
    for word in words:
        if group and size + 1 + len(word) > _CHUNK:
            chunks.append(" ".join(group))
            group, size = [], 0
        group.append(word)
        size += len(word) + (1 if size else 0)
    if group:
        chunks.append(" ".join(group))
    out = " ".join(scrub_detail(chunk, root) for chunk in chunks)
    return out if len(out) <= cap else out[: cap - 3].rstrip() + "..."


def _hygienic(text: str) -> str:
    """*text* unchanged when it passes ``check_path_hygiene``; ``PATH_WITHHELD`` when it does not."""
    try:
        check_path_hygiene(text)
    except ValueError:
        return PATH_WITHHELD
    return text


def _sizing_doc(sizing_text: Optional[str]) -> Mapping[str, Any]:
    """The sizing's top-level mapping; unreadable or absent text reads as empty."""
    if not sizing_text or not sizing_text.strip():
        return {}
    try:
        import yaml

        doc = yaml.safe_load(sizing_text)
    except Exception:  # noqa: BLE001 - tolerant reader: an unreadable sizing holds no task
        return {}
    return doc if isinstance(doc, dict) else {}


def _text_or_none(value: object) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _items(values: Iterable[object], empty: str, root: Optional[Union[str, os.PathLike]]) -> list[str]:
    """Up to ``MAX_ITEMS`` bounded items, then ``+N more``; *empty* when none."""
    kept = [
        _bounded(v, LANDED_LINE_CAP if str(v).startswith(LANDED_PREFIX) else ITEM_CAP, root)
        for v in values if str(v).strip()
    ]
    if not kept:
        return [empty]
    if len(kept) > MAX_ITEMS:
        return kept[:MAX_ITEMS] + [f"+{len(kept) - MAX_ITEMS} more"]
    return kept


def build_validation(
    sizing_text: Optional[str],
    *,
    ran: Iterable[object] = (),
    not_checked: Iterable[object] = (),
    root: Optional[Union[str, os.PathLike]] = None,
) -> dict[str, Any]:
    """The run-end ``validation`` block with the keys in ``KEYS``.

    *sizing_text* is the run's sizing document: ``stated_task`` is its ``intent`` and
    ``exit_criterion`` its ``exit_criterion.statement``, marked ``[unaccepted]`` when no
    PM or APM accepted it; either absent reads ``not held``. *ran* and *not_checked* are the
    caller's recorded evidence; an empty one reads ``nothing recorded as ...``. Paths under *root* become
    repo-relative, any other path ``<path>``.
    """
    doc = _sizing_doc(sizing_text)
    task = _text_or_none(doc.get("intent"))
    crit_doc = doc.get("exit_criterion")
    crit_doc = crit_doc if isinstance(crit_doc, dict) else {}
    criterion = _text_or_none(crit_doc.get("statement"))
    if criterion is None:
        criterion_text = NOT_HELD
    else:
        marker = UNACCEPTED if lacks_human_acceptance(crit_doc.get("accepted")) else ""
        criterion_text = _bounded(criterion, TEXT_CAP - len(marker), root) + marker
    block = {
        "em_duty": EM_DUTY,
        "stated_task": _bounded(task, TEXT_CAP, root) if task else NOT_HELD,
        "exit_criterion": criterion_text,
        "ran": _items(ran, NOTHING_RAN, root),
        "not_checked": _items(not_checked, NOTHING_UNCHECKED, root),
    }
    for key, value in block.items():
        block[key] = [_hygienic(t) for t in value] if isinstance(value, list) else _hygienic(value)
    return block


def _list_text(value: object, empty: str) -> str:
    items = [str(v) for v in value] if isinstance(value, (list, tuple)) else []
    return "; ".join(items) if items else empty


def render_line(block: object) -> str:
    """One line of at most ``LINE_CAP`` characters; a missing key or non-mapping reads ``not held``."""
    data = block if isinstance(block, Mapping) else {}
    duty = _bounded(data.get("em_duty") or EM_DUTY, 2 * ITEM_CAP)
    task = _bounded(data.get("stated_task") or NOT_HELD, TEXT_CAP)
    crit = _bounded(data.get("exit_criterion") or NOT_HELD, TEXT_CAP)
    ran = _bounded(_list_text(data.get("ran"), NOT_HELD), MAX_ITEMS * (ITEM_CAP + 2) + 12)
    gap = _bounded(_list_text(data.get("not_checked"), NOT_HELD), MAX_ITEMS * (ITEM_CAP + 2) + 12)
    return f"Validation: {duty} Task: {task}. Criterion: {crit}. Ran: {ran}. Not checked: {gap}."
