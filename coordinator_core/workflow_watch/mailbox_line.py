"""Block until the EM mailbox gains a line, print it, exit 0.

Run as a background command (`run_in_background=true`): the process exits on the event, so the
harness re-invokes the EM. No Monitor wrapper, hence no Monitor timeout. Default start is the
file's current end; `--from-start` delivers lines already present.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):
    _engine_root = str(Path(__file__).resolve().parents[2])
    if _engine_root not in sys.path:
        sys.path.insert(0, _engine_root)

from coordinator_core.agent_pipe import inbox_receipts
from coordinator_core.workflow_watch.tail import TailReader

POLL_SECONDS = 1.0


def wait_for_line(path: str, *, from_start: bool = False, poll_seconds: float = POLL_SECONDS) -> str:
    """Return the complete lines appended at or after the start point, newline-joined.

    All lines that landed in the same poll are returned: the process exits after one delivery,
    so a line dropped here is never seen by the EM.
    """
    reader = TailReader(path)
    if not from_start:
        try:
            reader._line_offset = os.stat(path).st_size
        except OSError:
            pass
    while True:
        lines = reader.poll_lines()
        if lines:
            return "\n".join(lines)
        time.sleep(poll_seconds)


def write_receipts(text: str) -> int:
    """Stamp one arrival receipt per PipeMessage JSON line in `text`; return how many were written.

    A line that is not a JSON object carrying id, sender_conversation and to_session, or a store
    write that raises, is skipped: delivery has already happened and the exit status is unaffected.
    """
    written = 0
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        msg_id, sender, to_session = rec.get("id"), rec.get("sender_conversation"), rec.get("to_session")
        if not (isinstance(msg_id, str) and isinstance(sender, str) and isinstance(to_session, str)):
            continue
        try:
            inbox_receipts.write(sender, msg_id, to_session, datetime.now(timezone.utc).isoformat())
        except (OSError, ValueError, inbox_receipts.ReceiptRootMissing):
            continue
        written += 1
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mailbox_line")
    parser.add_argument("path")
    parser.add_argument("--from-start", action="store_true")
    args = parser.parse_args(argv)
    text = wait_for_line(args.path, from_start=args.from_start)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()
    write_receipts(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
