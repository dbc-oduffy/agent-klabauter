"""The halted-run reminder budget: old halts inject 0 bytes, one fresh halt injects one line under 200 bytes."""

from __future__ import annotations

import json
import os
import time

from coordinator_core.ask_spool import notice
from coordinator_core.hooks import postuse_advisory_dispatch


def _write_halts(root, session, entries):
    path = notice.notice_path(str(root), session)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for run_id, at, reason in entries:
            fh.write(json.dumps({"run_id": run_id, "status": "halted", "halted": "unlanded_ask_no_sizing", "reason": reason, "at": at}) + "\n")


def _sync(root, session="s1"):
    return postuse_advisory_dispatch._ask_spool_notice_sync(session, str(root))


def test_twenty_old_halted_runs_inject_zero_bytes_then_one_new_halt_injects_one_short_line(tmp_path):
    old = time.time() - notice.HALT_FRESH_S - 3600
    _write_halts(tmp_path, "s1", [("run-old-%d" % i, old + i, "Reminder %d, unresolved for 3h " % i + "x" * 400) for i in range(20)])

    assert _sync(tmp_path) == ""

    assert notice.append_halt_notice(str(tmp_path), "s1", "run-new", "unlanded_ask_no_sizing", "boom " * 200)
    text = _sync(tmp_path)

    assert "run-new" in text and "\n" not in text
    assert len(text.encode("utf-8")) < 200
    assert _sync(tmp_path) == ""


def test_two_fresh_halts_in_one_call_yield_one_line_and_the_other_is_never_reinjected(tmp_path):
    now = time.time()
    _write_halts(tmp_path, "s1", [("run-a", now - 5, "x"), ("run-b", now - 1, "y")])

    text = _sync(tmp_path)

    assert text.count("\n") == 0 and "run-b" in text
    _write_halts(tmp_path, "s1", [("run-a", now - 5, "x")])
    assert _sync(tmp_path) == ""


def test_a_halt_held_for_another_session_renders_nothing(tmp_path):
    _write_halts(tmp_path, "s1", [("run-h", time.time(), "[holding for session s9, which is gone] boom")])

    assert _sync(tmp_path) == ""


def test_an_oversized_multibyte_run_id_still_fits_the_byte_budget(tmp_path):
    _write_halts(tmp_path, "s1", [("run-" + "é" * 300, time.time(), "x")])

    assert 0 < len(_sync(tmp_path).encode("utf-8")) < 200


def test_non_halted_kinds_render_as_before_beside_a_suppressed_old_halt(tmp_path):
    notice.append_notice(str(tmp_path), "s1", "abc", "run-1")
    _write_halts(tmp_path, "s1", [("run-old", time.time() - notice.HALT_FRESH_S - 100, "x")])

    text = _sync(tmp_path)

    assert text.startswith("Your spooled ask abc minted run run-1") and "run-old" not in text
