"""Test counts in a delivery note or receipt, judged against the cited verdict file they quote.

A text that states `<n> passed|failed|error(s)` must cite `[verdict: <repo-rel path> sha256:<64 hex>]`
(an `overlay-verdict.json` or a `test-leg.json`); `cited_count_gate` refuses an uncited count, a citation
whose hash does not match the file, counts the file does not carry, a verdict that never counted tests,
and a timed-out verdict presented as a finished tally. Pure: no subprocess.

Also the home of the cause strings an overlay verdict records when it measured nothing countable.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path, PurePosixPath
from typing import Mapping, Optional

CAUSE_OWN_DELTA_MISSING = "own_delta_missing"
CAUSE_ZERO_TESTS = "zero_tests"
CAUSE_EMPTY_ARGV = "empty_argv"
CAUSE_OVERLAY_INCOMPLETE = "overlay_incomplete"
STALE_DETAIL = "stale"
TEST_COUNT_REFUSED = "test-count-uncited"

#: Causes after which an overlay verdict measured nothing, so no count may cite it.
UNCOUNTED_CAUSES = frozenset({CAUSE_OWN_DELTA_MISSING, CAUSE_ZERO_TESTS, CAUSE_EMPTY_ARGV, CAUSE_OVERLAY_INCOMPLETE})

_COUNT = re.compile(r"\b(\d+)\s+(passed|failed|errors?)\b", re.I)
_CITATION = re.compile(r"\[verdict:\s*(\S+)\s+sha256:([0-9a-fA-F]{64})\]")
_TIMED_OUT = re.compile(r"\btimed[ _-]?out\b", re.I)
_ANCHOR_CAP = 120


def _kind(word: str) -> str:
    word = word.lower()
    return "error" if word.startswith("error") else word


def _counts_of(text: str) -> dict:
    """`{kind: n}` of the counts in `text`; a kind stated twice keeps the larger figure."""
    found: dict = {}
    for m in _COUNT.finditer(text):
        kind, n = _kind(m.group(2)), int(m.group(1))
        found[kind] = max(n, found.get(kind, 0))
    return found


def _summary_counts(line: str) -> dict:
    return _counts_of(line.partition(": ")[2] if re.match(r"^[^\d]*: ", line) else line)


def _last_summary(detail: str) -> str:
    for line in reversed(detail.splitlines()):
        text = line.strip().strip("=").strip()
        if _COUNT.search(text) and " in " in text:
            return text
    return ""


def _candidates(record: Mapping) -> list[dict]:
    """The count sets the verdict file supports: the summed total first, then each invocation alone."""
    if isinstance(record.get("tests_run"), int):
        failed = record.get("tests_failed") if isinstance(record.get("tests_failed"), int) else 0
        return [{"passed": record["tests_run"] - failed, "failed": failed}]
    lines = [s for s in record.get("summaries") or () if isinstance(s, str)]
    if not lines and isinstance(record.get("detail"), str):
        last = _last_summary(record["detail"])
        lines = [last] if last else []
    each = [c for c in (_summary_counts(s) for s in lines) if c]
    if len(each) > 1:
        total: dict = {}
        for c in each:
            for kind, n in c.items():
                total[kind] = total.get(kind, 0) + n
        return [total, *each]
    return each


def _is_timed_out(record: Mapping) -> bool:
    return record.get("timed_out") is True or record.get("over_budget") is True


def _agrees(line_counts: Mapping, candidate: Mapping) -> bool:
    return all(candidate.get(kind, 0) == n for kind, n in line_counts.items())


def _read_cited(root: Path, rel: str, digest: str) -> tuple[Optional[Mapping], str]:
    """`(record, "")` for a citation that resolves, hashes and parses; else `(None, why)`."""
    posix = PurePosixPath(rel.replace("\\", "/"))
    if posix.is_absolute() or ".." in posix.parts or re.match(r"^[A-Za-z]:", rel):
        return None, f"`{rel}` is not a repo-relative path"
    path = root / Path(*posix.parts)
    try:
        data = path.read_bytes()
    except OSError:
        return None, f"`{rel}` is not readable"
    if hashlib.sha256(data).hexdigest() != digest.lower():
        return None, f"`{rel}` does not hash to the cited sha256"
    try:
        record = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, f"`{rel}` is not a JSON verdict"
    if not isinstance(record, Mapping):
        return None, f"`{rel}` is not a JSON verdict object"
    return record, ""


def _judge_line(root: Path, line: str, cited: list[tuple[str, str]]) -> Optional[tuple[str, str]]:
    """None when the line's counts are backed; else `(kind, why)` with kind `uncited`, `mismatch` or `timed_out`."""
    counts = _counts_of(_CITATION.sub("", line))
    if not counts:
        return None
    if not cited:
        return "uncited", "states a test count with no `[verdict: <path> sha256:<hex>]` citation"
    whys: list[str] = []
    timed_out_cited = False
    for rel, digest in cited:
        record, why = _read_cited(root, rel, digest)
        if record is None:
            whys.append(why)
            continue
        cause = record.get("zero_run_cause")
        if cause in UNCOUNTED_CAUSES or record.get("detail") == STALE_DETAIL:
            whys.append(f"`{rel}` is an uncounted verdict ({cause or STALE_DETAIL})")
            continue
        options = _candidates(record)
        if not options:
            whys.append(f"`{rel}` carries no test counts")
            continue
        if not any(_agrees(counts, c) for c in options):
            whys.append(f"`{rel}` does not carry those counts")
            continue
        if _is_timed_out(record) and not _TIMED_OUT.search(line):
            timed_out_cited = True
            whys.append(f"`{rel}` is a timed-out verdict; say it timed out and quote its partial counts")
            continue
        return None
    if timed_out_cited:
        return "timed_out", "; ".join(whys)
    return "mismatch", "; ".join(whys)


def cited_count_gate(root: Path, text: str) -> tuple[Optional[str], dict]:
    """`(refusal | None, reply_field)`; the reply is empty when `text` states no test count.

    A line stating counts is backed when a `[verdict: <repo-rel path> sha256:<64 hex>]` citation on the
    line (else any in the text) names a file that hashes to the cited value and whose counts equal the
    line's. A timed-out verdict backs a count only on a line that says it timed out, with the partial
    counts the verdict recorded. The refusal begins with `TEST_COUNT_REFUSED`.
    """
    if not text:
        return None, {}
    root = Path(root)
    all_cited = [(m.group(1), m.group(2)) for m in _CITATION.finditer(text)]
    refused: list[dict] = []
    checked = 0
    for line in text.splitlines():
        if not _counts_of(_CITATION.sub("", line)):
            continue
        checked += 1
        own = [(m.group(1), m.group(2)) for m in _CITATION.finditer(line)]
        verdict = _judge_line(root, line, own or all_cited)
        if verdict is not None:
            refused.append({"anchor": line.strip()[:_ANCHOR_CAP], "kind": verdict[0], "why": verdict[1]})
    if not checked:
        return None, {}
    reply: dict = {
        "checked": checked,
        "uncited": [r["anchor"] for r in refused if r["kind"] == "uncited"],
        "mismatched": [r["anchor"] for r in refused if r["kind"] == "mismatch"],
        "timed_out": [r["anchor"] for r in refused if r["kind"] == "timed_out"],
    }
    if not refused:
        return None, reply
    parts = [f"{TEST_COUNT_REFUSED}:"]
    parts += [f"`{r['anchor']}` {r['why']}." for r in refused]
    parts.append(
        "Cite the verdict file the counts came from as `[verdict: <repo-rel path> sha256:<64 hex>]` "
        "(an overlay-verdict.json or test-leg.json) and quote its counts as recorded; a timed-out verdict is "
        "reported as timed out with its partial counts."
    )
    return " ".join(parts), reply
