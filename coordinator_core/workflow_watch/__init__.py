
from __future__ import annotations

import argparse
import json
import re
import sys
import time

from coordinator_core.workflow_watch.render import JournalRenderer
from coordinator_core.workflow_watch.stall import EXIT_HALTED_USAGE_LIMIT, scan_for_usage_limit
from coordinator_core.workflow_watch.stamp import reconcile as _reconcile_run
from coordinator_core.workflow_watch.stamp import stamp_terminal
from coordinator_core.workflow_watch.terminal import TerminalWatcher

DEFAULT_POLL_INTERVAL_SECONDS = 1.0
STALL_SCAN_INTERVAL_SECONDS = 5.0

# The wall-clock cap this watcher enforces on itself, independent of any
# timeout_ms a model may have retyped into the Monitor call that launched
# it (see the plan's persistent-arming bullet and prime_exit_criterion).
# Matches the spike's own 30-minute measurement window above.
#
# DEFAULT_CAP_MS is this same bound in milliseconds, DERIVED from the seconds
# value rather than restated, so the two cannot drift apart. The units are not
# interchangeable and the split is not cosmetic: this module's `--cap` argv is
# in SECONDS, while the `timeout_ms` the PostToolUse advisory (C4) emits into a
# Monitor call is in MILLISECONDS. C4 imports DEFAULT_CAP_MS for the Monitor
# field and DEFAULT_CAP_SECONDS for the `--cap` it writes into the command line.
DEFAULT_CAP_SECONDS = 30 * 60
DEFAULT_CAP_MS = int(DEFAULT_CAP_SECONDS * 1000)


def _make_renderer(journal_path: str) -> JournalRenderer:
    return JournalRenderer(journal_path)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python3 -m coordinator_core.workflow_watch",
        description=(
            "Poll a launching session transcript and run journal for one "
            "background Workflow task until it reaches a terminal state or "
            "this watcher's own wall-clock cap elapses."
        ),
    )
    parser.add_argument(
        "--transcript",
        help=(
            "Absolute path to the launching session transcript, taken "
            "verbatim from the hook's transcript_path — no path is "
            "reconstructed from parts. Required unless --reconcile is given."
        ),
    )
    parser.add_argument(
        "--journal",
        help=(
            "Absolute path to the run's journal.jsonl, derivable from "
            "transcriptDir+runId in the launch result. Required unless "
            "--reconcile is given."
        ),
    )
    parser.add_argument(
        "--task-id",
        help=(
            "The harness TASK id to match terminal records against (never "
            "the wf_ run id). Required unless --reconcile is given."
        ),
    )
    parser.add_argument(
        "--reconcile",
        metavar="RUN_DIR",
        help=(
            "Stamp a run nobody was watching, for a run whose watcher never "
            "ran or already exited: takes a run dir (the wf_* directory) or "
            "its journal.jsonl path verbatim, locates the launching "
            "transcript from that path's own location, and stamps the "
            "terminal record if one can be positively matched. Mutually "
            "exclusive with --transcript/--journal/--task-id; exits "
            "non-zero without writing anything on any ambiguity."
        ),
    )
    parser.add_argument(
        "--follow",
        action="store_true",
        help=(
            "Render each journal event line as it arrives, in addition to "
            "the terminal line. Default is silent-until-terminal: exactly "
            "one `terminal: <status>` line on stdout, and the exit "
            "codes are the same either way (0 terminal, 1 cap, 2 usage, 3 usage-limit halt)."
        ),
    )
    parser.add_argument(
        "--script-path",
        help=(
            "The Workflow script the run was launched from. Named in the usage-limit "
            "halt's resume command; a placeholder is printed when absent."
        ),
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL_SECONDS,
        help="Seconds between polls (default: %(default)s).",
    )
    parser.add_argument(
        "--cap",
        type=float,
        default=DEFAULT_CAP_SECONDS,
        help="Wall-clock cap in seconds this watcher enforces on itself (default: %(default)s).",
    )
    return parser.parse_args(argv)


def _repo_root_from_cwd():
    """First of cwd and its parents holding the warp run-dir root, else None."""
    from pathlib import Path

    from coordinator_core.ops.dispatch_emit import ask_contract

    return next((p for p in (Path.cwd(), *Path.cwd().parents) if (p / ask_contract.RUN_DIR_ROOT).is_dir()), None)


def _emit_cost(journal_path: str, script_path: str | None = None) -> None:
    """Write run-cost.json and the ceremony spend row, tighten the repo's ratchet, after the terminal line.

    Prints `cost: breach <metrics>` on a breach. Never raises and prints nothing on failure: the
    terminal line and exit code are already final. No resolvable repo root skips the spend row and
    the tightening; a repo without coordinator_core/workflow_watch/run_cost_ratchet.json skips the latter.
    """
    try:
        import os

        from coordinator_core.usage import run_spend
        from coordinator_core.workflow_watch import run_report  # lazy: run_report -> usage.agent_usage -> this package
        report, scan = run_report.scan_and_report(journal_path)
        path = run_report.write_record(journal_path, report=report)
        with open(path, encoding="utf-8") as fh:
            ratchet = json.load(fh).get("ratchet") or {}
        breaches = sorted(m for m, b in ratchet.items() if b.get("verdict") == "breach")
        if breaches:
            print(f"cost: breach {' '.join(breaches)}")
            sys.stdout.flush()
        root = _repo_root_from_cwd()
        if root is None:
            return
        wf_dir = os.path.dirname(os.path.abspath(journal_path))
        run_spend.record_run(
            wf_dir, str(root), os.path.basename(wf_dir), run_spend.ceremony_of(script_path),
            scan=scan, script_path=script_path,
        )
        ratchet_file = root / "coordinator_core" / "workflow_watch" / "run_cost_ratchet.json"
        if ratchet_file.is_file():
            run_report.tighten(ratchet, str(ratchet_file))
    except Exception:
        pass


def _submitted_run(root, script_path: str):
    """(run_id, sizing_rel) of the newest submission under `root` naming `script_path`, else None."""
    found = _submitted_launch(root, script_path)
    return None if found is None else found[:2]


def _submitted_launch(root, script_path: str) -> tuple[str, str | None, float] | None:
    """(run_id, sizing_rel, submitted_at) of the newest submission under `root` naming `script_path`, else None."""
    from pathlib import Path

    from coordinator_core import warp_live  # lazy: warp_live -> dispatch_emit -> this package

    best = None
    base = Path(root) / warp_live.RUN_DIR_ROOT
    for sub in base.glob(f"*/{warp_live.SUBMISSION_FILE}"):
        rec = warp_live._read_json(sub)
        if not rec or not warp_live._same_path(rec.get("script_path"), script_path):
            continue
        at = rec.get("submitted_at")
        at = at if isinstance(at, (int, float)) else 0.0
        if best is None or at >= best[0]:
            best = (at, str(rec.get("run_id") or sub.parent.name), rec.get("sizing_rel") or None)
    return _deferred_start_launch(root, script_path) if best is None else (best[1], best[2], best[0])


_DEFER_PARAMS_FILE_RE = re.compile(r'^const PARAMS_FILE = ("(?:[^"\\]|\\.)*");$', re.MULTILINE)
_DEFER_RUN_IDS_RE = re.compile(r"^const RUN_IDS = (\[[^\n]*\]);$", re.MULTILINE)
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _deferred_start_launch(root, script_path: str) -> tuple[str, str | None, float] | None:
    """(run_id, sizing_rel, submitted_at) of the run a deferred or minted start script started, else None.

    A defer script is named by no submission; the run is the `preminted_run_id` of the params file the script
    names, or an id of the minted-start script's `RUN_IDS`; its submission carries the sizing. One script read
    and one params read, no directory scan. A `RUN_IDS` of several ids names the first whose run-stage.json is
    still `staged`: the script can end unrecorded after the others started cleanly, and those are never halted."""
    from pathlib import Path

    from coordinator_core import warp_live  # lazy: warp_live -> dispatch_emit -> this package
    from coordinator_core.ops.dispatch_emit import ask_contract

    try:
        script = Path(script_path)
        if not script.name.startswith("defer-") or not script.name.endswith(".workflow.mjs"):
            return None
        script = script if script.is_absolute() else Path(root) / script
        text = script.read_text(encoding="utf-8")
        match = _DEFER_PARAMS_FILE_RE.search(text)
        if match:
            params = json.loads(Path(json.loads(match.group(1))).read_text(encoding="utf-8"))
            ids = [params.get("preminted_run_id")] if isinstance(params, dict) else []
        else:
            ids_match = _DEFER_RUN_IDS_RE.search(text)
            ids = json.loads(ids_match.group(1)) if ids_match else []
        ids = [i for i in ids if isinstance(i, str) and _RUN_ID_RE.match(i)] if isinstance(ids, list) else []
        if len(ids) > 1:
            ids = [i for i in ids if (ask_contract.read_run_stage(Path(root), i) or {}).get("stage") == "staged"][:1]
        if not ids:
            return None
        run_id = ids[0]
        rec = warp_live._read_json(Path(root) / warp_live.RUN_DIR_ROOT / run_id / warp_live.SUBMISSION_FILE)
        if not rec:
            return None
        at = rec.get("submitted_at")
        return run_id, rec.get("sizing_rel") or None, at if isinstance(at, (int, float)) else 0.0
    except Exception as exc:
        print(f"advisory: deferred start launch unresolved for {script_path}: {exc!r}", file=sys.stderr)
        return None


def _park_halt_writes(base, run_id: str, marker, script_path: str | None) -> dict | None:
    """Route a just-written halt `marker` through `dispatch.land_run` halted mode so the run's
    unlanded writes are landed or parked; a refusal is an advisory line and the marker stands.
    Returns the land reply, else None. Never raises."""
    if marker is None:
        return None
    record_dir = halted = None
    try:
        from pathlib import Path

        from coordinator_core.ops.dispatch_emit import halted_run, land_run_halt

        record_dir = Path(marker).parent
        halted = halted_run.read_strict(record_dir)
        if not isinstance(halted, dict) or not halted.get("halted"):
            return None
        base = Path(base)
        reply = land_run_halt.land(
            base, base, {"halted_by": halted, "run_id": run_id, "script_path": script_path},
        )
        if isinstance(reply, dict) and not reply.get("error") and not reply.get("refused"):
            return reply
        detail = (reply.get("error") or reply.get("refused")) if isinstance(reply, dict) else reply
        print(f"advisory: halt land refused for {run_id}: {detail}", file=sys.stderr)
        _restore_marker(record_dir, halted)
        return reply if isinstance(reply, dict) else None
    except Exception as exc:
        try:
            print(f"advisory: halt land failed for {run_id}: {exc}", file=sys.stderr)
        except Exception:
            pass
        _restore_marker(record_dir, halted)
        return None


def _restore_marker(record_dir, original) -> None:
    """Put back the marker a refused land rewrote, so the marker the lander wrote stands; never raises."""
    if record_dir is None or not isinstance(original, dict):
        return
    try:
        from coordinator_core.ops.dispatch_emit import halted_run

        if halted_run.read_strict(record_dir) != original:
            halted_run._write(record_dir, original)
    except Exception:
        pass


def _write_usage_limit_halt(journal_path: str, script_path: str | None, root=None) -> None:
    """Land `halted.json` for the ask run launched from `script_path`; never raises."""
    if not script_path:
        return
    try:
        from pathlib import Path

        from coordinator_core.ops.dispatch_emit import ask_contract
        from coordinator_core.ops.dispatch_emit.usage_limit_halt import halt_run_on_usage_limit

        base = Path(root) if root is not None else next(
            (p for p in (Path.cwd(), *Path.cwd().parents) if (p / ask_contract.RUN_DIR_ROOT).is_dir()), None
        )
        if base is None:
            return
        found = _submitted_run(base, script_path)
        if found is None:
            return
        run_id, sizing_rel = found
        marker = halt_run_on_usage_limit(
            ask_contract.record_dir(base, run_id), journal_path,
            sizing_rel=sizing_rel, script_path=script_path, now=time.time(),
        )
        _park_halt_writes(base, run_id, marker, script_path)
    except Exception:
        pass


def _write_returned_halt(result_text: str | None, script_path: str | None, root=None) -> None:
    """Land `halted.json` when the finished run's script returned `halted_by` or a research stage halt unrecorded;
    never raises."""
    if not script_path or not result_text:
        return
    try:
        from pathlib import Path

        from coordinator_core.ops.dispatch_emit import ask_contract
        from coordinator_core.ops.dispatch_emit.research_close_halt import record_returned_refusal
        from coordinator_core.ops.dispatch_emit.returned_halt import (
            land_returned_halt,
            research_run_id,
            write_research_stage_halt,
        )
        from coordinator_core.workflow_watch.stamp import _parse_result_payload

        result = _parse_result_payload(result_text)
        if result is None:
            return
        halted_by = isinstance(result.get("halted_by"), dict)
        if not halted_by and "halted" not in result and "segment_halts" not in result:
            return
        base = Path(root) if root is not None else next(
            (p for p in (Path.cwd(), *Path.cwd().parents) if (p / ask_contract.RUN_DIR_ROOT).is_dir()), None
        )
        found = None if base is None else _submitted_launch(base, script_path)
        if found is None and isinstance(result.get("launchers"), list):
            # A multi-repo script sits in its first repo's scratch/warp; the session's cwd may be a third repo.
            script_dir = Path(script_path).parent
            if script_dir.is_absolute() and script_dir.name == "warp" and script_dir.parent.name == "scratch":
                base = script_dir.parents[1]
                found = _submitted_launch(base, script_path)
        if base is None:
            return
        run_id = research_run_id(found[0] if found else None, script_path)
        if run_id and record_returned_refusal(base, run_id, result):
            return
        if not halted_by:
            if run_id:
                _park_halt_writes(base, run_id, write_research_stage_halt(base, run_id, result), script_path)
            return
        if found is None:
            return
        run_id, _sizing_rel, launched_at = found
        marker = land_returned_halt(ask_contract.record_dir(base, run_id), result, launched_at=launched_at)
        _park_halt_writes(base, run_id, marker, script_path)
    except Exception:
        pass


def _write_commit_stage_halt(
    journal_path: str, terminal_status: str, script_path: str | None, root=None
) -> None:
    """Land `halted.json` when the finished run's commit-stage leg was cancelled or failed; never raises."""
    if not script_path:
        return
    try:
        from pathlib import Path

        from coordinator_core.ops.dispatch_emit import ask_contract
        from coordinator_core.ops.dispatch_emit.commit_stage_halt import halt_run_on_commit_stage_end

        base = Path(root) if root is not None else next(
            (p for p in (Path.cwd(), *Path.cwd().parents) if (p / ask_contract.RUN_DIR_ROOT).is_dir()), None
        )
        if base is None:
            return
        found = _submitted_launch(base, script_path)
        if found is None:
            return
        run_id, sizing_rel, launched_at = found
        marker = halt_run_on_commit_stage_end(
            ask_contract.record_dir(base, run_id), journal_path,
            terminal_status=terminal_status, sizing_rel=sizing_rel, launched_at=launched_at,
        )
        _park_halt_writes(base, run_id, marker, script_path)
    except Exception:
        pass


def _write_unrecorded_end_halt(
    journal_path: str, terminal_status: str, script_path: str | None, root=None
) -> None:
    """Land `halted: run-ended-unrecorded` when the run ended with no `halted.json` and no committed
    commit leg; never raises."""
    if not script_path:
        return
    try:
        from pathlib import Path

        from coordinator_core.ops.dispatch_emit import ask_contract
        from coordinator_core.workflow_watch import stall
        from coordinator_core.ops.dispatch_emit.commit_stage_halt import (
            commit_leg_outcome,
            halt_run_on_unrecorded_end,
        )

        base = Path(root) if root is not None else next(
            (p for p in (Path.cwd(), *Path.cwd().parents) if (p / ask_contract.RUN_DIR_ROOT).is_dir()), None
        )
        if base is None:
            return
        found = _submitted_launch(base, script_path)
        if found is None:
            return
        run_id, sizing_rel, _launched_at = found
        outcome = commit_leg_outcome(stall._tail_text(journal_path, stall.JOURNAL_TAIL_BYTES))
        if outcome is not None and outcome[1] in ("committed", "rows-unlanded"):
            return
        marker = halt_run_on_unrecorded_end(
            ask_contract.record_dir(base, run_id), terminal_status=terminal_status, sizing_rel=sizing_rel,
        )
        _park_halt_writes(base, run_id, marker, script_path)
    except Exception:
        pass


def _watch(
    transcript_path: str,
    journal_path: str,
    task_id: str,
    poll_interval: float,
    cap_seconds: float,
    follow: bool = False,
    script_path: str | None = None,
) -> int:
    watcher = TerminalWatcher(transcript_path, task_id)
    # No per-event Monitor invitation left to serve here (see the module's
    # own history: docs/plans/2026-09-26-coordinator-remedies-engine-items.md
    # C3, R2) -- the renderer is built ONLY under --follow. Left unbuilt in
    # the default case, not merely un-polled, so a caller reading `renderer`
    # after this line can tell "opted out" apart from "polled and had
    # nothing to say" without a follow flag threaded through every site.
    renderer = _make_renderer(journal_path) if follow else None
    deadline = time.monotonic() + cap_seconds
    next_stall_scan = 0.0

    while True:
        if renderer is not None:
            for line in renderer.poll():
                print(line)
                sys.stdout.flush()

        record = watcher.check_record()
        if record is not None:
            try:
                stamp_terminal(journal_path, task_id, record)
            except Exception:
                pass
            _write_returned_halt(record.result_text, script_path)
            _write_commit_stage_halt(journal_path, record.status, script_path)
            _write_unrecorded_end_halt(journal_path, record.status, script_path)
            print(f"terminal: {record.status}")
            sys.stdout.flush()
            _emit_cost(journal_path, script_path)
            return 0

        if time.monotonic() >= next_stall_scan:
            next_stall_scan = time.monotonic() + STALL_SCAN_INTERVAL_SECONDS
            halt = scan_for_usage_limit(journal_path, time.time())
            if halt is not None:
                _write_usage_limit_halt(journal_path, script_path)
                print(halt.line(script_path) if script_path else halt.line())
                sys.stdout.flush()
                return EXIT_HALTED_USAGE_LIMIT

        if time.monotonic() >= deadline:
            print(
                f"cap reached ({cap_seconds}s) without a terminal record for task {task_id}",
                file=sys.stderr,
            )
            return 1

        time.sleep(poll_interval)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    if args.reconcile is not None:
        return _reconcile_run(args.reconcile)

    if not (args.transcript and args.journal and args.task_id):
        print(
            "--transcript, --journal and --task-id are all required unless "
            "--reconcile is given",
            file=sys.stderr,
        )
        return 2

    return _watch(
        transcript_path=args.transcript,
        journal_path=args.journal,
        task_id=args.task_id,
        poll_interval=args.poll_interval,
        cap_seconds=args.cap,
        follow=args.follow,
        script_path=args.script_path,
    )


if __name__ == "__main__":
    sys.exit(main())
