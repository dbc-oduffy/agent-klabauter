"""coordinator_core.learn_lessons_assemble.batch -- one bounded native batch of
candidate-restatement reconciliations for Distill Prepare.

`learn-lessons-reconcile-candidates-batch SPEC_FILE` takes a JSON array of
`{topic_key, wiki_path, text_file}` objects and prints one JSON object keyed by
`topic_key`, each value `{wiki_path, status, candidate_restatements}` (an error
row carries `error` instead). Candidate selection is
`learn_lessons_assemble.candidates_for_text`, the same call the single-topic
command makes; this module only adds the spec contract and its bounds.

Exit codes: 0 every final row ok; 1 at least one final row is an error (a
completed batch -- never a reason to replay); 2 a malformed or over-limit whole
request, with a stderr message and an empty stdout.

Negative-spec:
    - Do NOT change candidate selection here; it lives in `__init__`.
    - Do NOT read a topic file before the whole spec validated.
    - Do NOT let one topic's failure stop its neighbours.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, NamedTuple, Optional

from coordinator_core.learn_lessons_assemble import candidates_for_text

EXIT_OK = 0
EXIT_TOPIC_ERROR = 1
EXIT_REJECTED = 2

MAX_SPEC_BYTES = 1 << 20
MAX_ROWS = 512
MAX_FILE_BYTES = 2 << 20
MAX_AGGREGATE_BYTES = 32 << 20
MAX_RESPONSE_BYTES = 8 << 20
DEADLINE_SECONDS = 20.0

_FIELDS = ("topic_key", "wiki_path", "text_file")
_PROG = "learn-lessons-reconcile-candidates-batch"
_SCALAR_PROG = "learn-lessons-reconcile-candidates"


class BatchRejected(Exception):
    """A malformed or over-limit whole request: exit 2, stderr only."""


class _FileTooLarge(Exception):
    pass


class BatchOutcome(NamedTuple):
    exit_code: int
    rows: Optional[dict[str, dict[str, Any]]]


class _Budget:
    def __init__(self, limit: int, deadline: float) -> None:
        self.remaining = limit
        self.deadline = deadline

    def check_deadline(self) -> None:
        """Checked between rows only; one row's selection time is not interrupted."""
        if time.monotonic() > self.deadline:
            raise BatchRejected(f"deadline of {DEADLINE_SECONDS:g}s exceeded")

    def take(self, nbytes: int) -> None:
        self.remaining -= nbytes
        if self.remaining < 0:
            raise BatchRejected(f"aggregate topic-file reads exceed {MAX_AGGREGATE_BYTES} bytes")


def parse_spec(raw: bytes) -> list[dict[str, str]]:
    """Validate the whole spec; raises `BatchRejected` before any topic file is read."""
    if len(raw) > MAX_SPEC_BYTES:
        raise BatchRejected(f"spec exceeds {MAX_SPEC_BYTES} bytes")
    try:
        spec = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise BatchRejected(f"spec is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(spec, list):
        raise BatchRejected("spec must be a JSON array of objects")
    if len(spec) > MAX_ROWS:
        raise BatchRejected(f"spec has {len(spec)} rows, more than {MAX_ROWS}")
    for index, row in enumerate(spec):
        if not isinstance(row, dict):
            raise BatchRejected(f"spec row {index} is not an object")
        for field in _FIELDS:
            if not isinstance(row.get(field), str):
                raise BatchRejected(f"spec row {index} needs a string {field}")
    return spec


def _read_bounded(path: Path, budget: _Budget) -> str:
    """invariant: reads at most MAX_FILE_BYTES + 1 bytes, so a file that grows
    during the read cannot exceed the bound; decoding replaces bad UTF-8."""
    with open(path, "rb") as handle:
        data = handle.read(MAX_FILE_BYTES + 1)
    budget.take(min(len(data), MAX_FILE_BYTES))
    if len(data) > MAX_FILE_BYTES:
        raise _FileTooLarge(f"{path} exceeds {MAX_FILE_BYTES} bytes")
    return data.decode("utf-8", errors="replace")


def _resolve(base: Path, name: str) -> Path:
    path = Path(name)
    return path if path.is_absolute() else base / path


def _reconcile_row(row: dict[str, str], base: Path, budget: _Budget) -> dict[str, Any]:
    wiki_path = row["wiki_path"]
    ok_empty = {"wiki_path": wiki_path, "status": "ok", "candidate_restatements": []}
    wiki = _resolve(base, wiki_path)
    if not wiki.exists():
        return ok_empty
    text_file = row["text_file"]
    try:
        incoming = _read_bounded(_resolve(base, text_file), budget)
    except _FileTooLarge as exc:
        return {"wiki_path": wiki_path, "status": "error", "error": str(exc)}
    except OSError as exc:
        return {
            "wiki_path": wiki_path,
            "status": "error",
            "error": f"{_SCALAR_PROG}: could not read --text-file {text_file!r}: {exc}",
        }
    if not wiki.is_file():
        return ok_empty
    try:
        target_text = _read_bounded(wiki, budget)
    except _FileTooLarge as exc:
        return {"wiki_path": wiki_path, "status": "error", "error": str(exc)}
    except OSError as exc:
        return {
            "wiki_path": wiki_path,
            "status": "error",
            "error": f"{_PROG}: could not read wiki target {wiki_path!r}: {exc}",
        }
    candidates, _meta = candidates_for_text(target_text, incoming)
    return {
        "wiki_path": wiki_path,
        "status": "ok",
        "candidate_restatements": [
            {"line": c["line"], "excerpt": c["excerpt"]} for c in candidates
        ],
    }


def reconcile_batch(spec_path: str, *, cwd: Optional[str] = None) -> BatchOutcome:
    """Run the whole batch. Relative `spec_path`, `wiki_path` and `text_file`
    resolve against `cwd` (default: the process cwd, which the warm door sets to
    the caller's cwd). Raises `BatchRejected` for a rejected whole request."""
    base = Path(cwd if cwd is not None else os.getcwd())
    try:
        with open(_resolve(base, spec_path), "rb") as handle:
            raw = handle.read(MAX_SPEC_BYTES + 1)
    except OSError as exc:
        raise BatchRejected(f"could not read spec file {spec_path!r}: {exc}") from exc
    spec = parse_spec(raw)

    budget = _Budget(MAX_AGGREGATE_BYTES, time.monotonic() + DEADLINE_SECONDS)
    rows: dict[str, dict[str, Any]] = {}
    for row in spec:
        budget.check_deadline()
        try:
            rows[row["topic_key"]] = _reconcile_row(row, base, budget)
        except BatchRejected:
            raise
        except Exception as exc:  # noqa: BLE001 - isolate one topic's failure from its neighbours
            rows[row["topic_key"]] = {
                "wiki_path": row["wiki_path"],
                "status": "error",
                "error": f"{_PROG}: unexpected failure: {exc}",
            }
    failed = any(value["status"] == "error" for value in rows.values())
    return BatchOutcome(EXIT_TOPIC_ERROR if failed else EXIT_OK, rows)


def main(argv: list[str]) -> int:
    if argv in (["--help"], ["-h"]):
        print(f"usage: {_PROG} SPEC_FILE")
        return EXIT_OK
    if len(argv) != 1 or argv[0].startswith("-"):
        print(f"usage: {_PROG} SPEC_FILE", file=sys.stderr)
        return EXIT_REJECTED
    try:
        outcome = reconcile_batch(argv[0])
        body = json.dumps(outcome.rows)
        if len(body.encode("utf-8")) > MAX_RESPONSE_BYTES:
            raise BatchRejected(f"response exceeds {MAX_RESPONSE_BYTES} bytes")
    except BatchRejected as exc:
        print(f"{_PROG}: {exc}", file=sys.stderr)
        return EXIT_REJECTED
    print(body)
    return outcome.exit_code
