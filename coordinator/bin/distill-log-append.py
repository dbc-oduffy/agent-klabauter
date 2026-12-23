#!/usr/bin/env python3
"""
coordinator/bin/distill-log-append.py — thin CLI wrapper over
coordinator_core.distill.log_append.

Purpose: the agent-klabauter-owned canonical-log WRITER. Every distill-run append to
`state/distillation-log.md` (or any canonical-format log file) should go THROUGH this
tool — never a hand-rolled string append — so the on-disk format can never drift from
what `coordinator_core.distill._common.parse_distillation_log` consumes.

Single-row usage:
    python3 coordinator/bin/distill-log-append.py --log-path state/distillation-log.md \\
        --path archive/specs/foo.md --disposition DISTILLED \\
        --fate "distilled into wiki/foo.md" --run-id 2026-07-12-abc123

Bulk usage (PREFERRED for any multi-row run — one invocation, all-or-nothing):
    python3 coordinator/bin/distill-log-append.py --log-path state/distillation-log.md \\
        --batch rows.jsonl
    ... | python3 coordinator/bin/distill-log-append.py --log-path state/distillation-log.md --batch -

  The batch file is JSON Lines: one JSON object per line with keys
  {"path": ..., "disposition": ..., "fate": ..., "run_id": ...}. `--run-id` may be
  given alongside `--batch` as a default for rows that omit "run_id" (a row-level
  "run_id" wins). Validation is atomic: every row is validated BEFORE any write —
  one bad row fails the whole batch and NOTHING is written.

`--log-path` names the old log file; once it is full, rows go to monthly shards in the
directory beside it (`state/distillation-log/<YYYY-MM>.md`). Callers never name a shard.

Emits a single-line JSON result object on stdout. Single-row: {"row": "<rendered row
text>", "header_opened": <bool>, "log_path": "<str>", "written_paths": ["<str>", ...]}.
Batch: {"rows_appended": <int>, "rows": ["<rendered row text>", ...], "log_path": "<str>",
"written_paths": [...]}. `written_paths` lists the files changed, in order: commit all of
them. Exits 0 on success; exits 1 with a JSON error object on stdout
({"error": "<message>"}) for an invalid disposition, empty field, malformed batch line, a
row too large for any shard, or a log locked by another writer. When files are left holding
part of a batch the error object also has "partial_files": ["<str>", ...]. SIGTERM or Ctrl-C
during a write restores the log before the process ends. After a killed multi-file write,
the next append refuses with "partial_files".

Negative-spec: does not rewrite existing rows, does not reorder `## Run` blocks, and
a refused batch writes nothing.

Relocated from bin/distill-log-append.py (DEC-3, 2026-07-23
Agent-klabauter-driven-ceremony-redesign) to coordinator/bin/ conventions — discoverability
(fleet `resolve-agent-klabauter-bin` machinery points at coordinator/bin, not top-level bin/)
plus Windows `.cmd` twin coverage. The old bin/ path is now a thin deprecation
forwarder; see that file. The engine root is resolved via cc_invoke's
resolve_colocated_agent_klabauter_root ladder: this file's own coordinator/bin/ parent-of-
parent location is tried FIRST (self-location, zero external dependency, cannot be
unset) and accepted once it probes as a real agent-klabauter checkout; the machine-local
registry lookup is a fallback reached only if that probe misses (this file has been
published/vendored to a location outside the agent-klabauter checkout).

Spec backlink: pln-distill-ceremony-mechanical-su-1bcb38 § C7
Spec backlink: pln-agent-klabauter-driven-ceremony-redesig-c7fe9a § C6
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
from pathlib import Path

def _bootstrap_engine() -> None:
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_colocated_engine_on_path

    try:
        require_colocated_engine_on_path(__file__)
    except RuntimeError as _exc:
        from engine_failure import EFFECT_NOT_RUN, message

        print(message(Path(__file__).name, _exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        sys.exit(1)


def _load_batch_rows(batch_arg: str, default_run_id: str | None) -> list[dict[str, str]]:
    if batch_arg == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(batch_arg).read_text(encoding="utf-8")

    rows: list[dict[str, str]] = []
    for lineno, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"batch line {lineno}: invalid JSON: {exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError(f"batch line {lineno}: expected a JSON object, got {type(obj).__name__}")
        if "run_id" not in obj and default_run_id:
            obj["run_id"] = default_run_id
        rows.append(obj)
    return rows


def main(argv: list[str] | None = None) -> int:
    _bootstrap_engine()
    from coordinator_core.distill.log_append import PartialLogWriteError, append_batch, render_row

    parser = argparse.ArgumentParser(
        description=(
            "Append canonical row(s) to a distillation log via the agent-klabauter writer. "
            "For multiple rows, ALWAYS use --batch (JSON Lines file, or '-' for stdin) — "
            "one invocation, validated all-or-nothing — never a loop of single-row calls "
            "and NEVER a hand-rolled string append."
        )
    )
    parser.add_argument("--log-path", required=True, help="Path to the canonical log file.")
    parser.add_argument(
        "--batch",
        help=(
            "Bulk mode: JSON Lines file of rows ('-' = stdin), one object per line: "
            '{"path": ..., "disposition": ..., "fate": ..., "run_id": ...}. '
            "All rows validated before any write; one bad row rejects the whole batch. "
            "Mutually exclusive with --path/--disposition/--fate."
        ),
    )
    parser.add_argument("--path", help="The distilled/archived spec path (single-row mode).")
    parser.add_argument(
        "--disposition",
        help="DISTILLED|PROMOTE|EPHEMERAL|SKIP|PRESERVE (single-row mode).",
    )
    parser.add_argument("--fate", help="Free-text fate description (single-row mode).")
    parser.add_argument(
        "--run-id",
        help=(
            "The distill run id grouping the row(s). Required in single-row mode; "
            "optional with --batch as the default for rows omitting \"run_id\"."
        ),
    )
    args = parser.parse_args(argv)

    single_row_args = [args.path, args.disposition, args.fate]
    if args.batch:
        if any(a is not None for a in single_row_args):
            parser.error("--batch is mutually exclusive with --path/--disposition/--fate")
    else:
        if any(a is None for a in single_row_args) or args.run_id is None:
            parser.error(
                "single-row mode requires --path, --disposition, --fate, and --run-id "
                "(or use --batch for bulk mode)"
            )

    try:
        if args.batch:
            rows = _load_batch_rows(args.batch, args.run_id)
        else:
            render_row(args.path, args.disposition, args.fate, args.run_id)
            rows = [
                {
                    "path": args.path,
                    "disposition": args.disposition,
                    "fate": args.fate,
                    "run_id": args.run_id,
                }
            ]
        plan = append_batch(Path(args.log_path), rows)
        if args.batch:
            payload = {
                "rows_appended": len(plan.results),
                "rows": [r.row_text for r in plan.results],
                "log_path": str(args.log_path),
            }
        else:
            payload = {
                "row": plan.results[0].row_text,
                "header_opened": plan.results[0].header_opened,
                "log_path": str(args.log_path),
            }
        payload["written_paths"] = [path.as_posix() for path, _prior, _new in plan.writes]
    except (ValueError, OSError) as exc:
        error: dict[str, object] = {"error": str(exc)}
        if isinstance(exc, PartialLogWriteError):
            error["partial_files"] = [path.as_posix() for path in exc.partial_files]
        json.dump(error, sys.stdout)
        sys.stdout.write("\n")
        return 1

    json.dump(payload, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    # SystemExit unwinds through write_append, which restores the log.
    signal.signal(signal.SIGTERM, lambda signum, _frame: sys.exit(128 + signum))
    sys.exit(main())
