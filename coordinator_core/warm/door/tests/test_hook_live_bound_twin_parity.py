"""Both door twins read a hook answer through door_core's shared probe-then-extend plan, never a flat 500ms read.

Source-level: door.c cannot be built or run off Windows. The POSIX twin's behaviour is driven end to end in
test_hook_live_engine_slow_guard_gets_verdict.py.
"""

from __future__ import annotations

import re

import pytest

from coordinator_core.warm.tests.door_test_support import DOOR_POSIX_C, DOOR_WINDOWS_C

_TWINS = pytest.mark.parametrize("source", [DOOR_WINDOWS_C, DOOR_POSIX_C], ids=lambda p: p.name)


def _text(source) -> str:
    return source.read_text(encoding="utf-8")


def _define(text: str, macro: str) -> int:
    match = re.search(rf"^#define\s+{macro}\s+(\d+)\s*$", text, re.MULTILINE)
    assert match, macro
    return int(match.group(1))


@_TWINS
def test_the_hook_read_site_asks_the_shared_plan_for_its_first_bound_and_its_extension(source):
    text = _text(source)
    assert "door_hook_first_read_ms(g_hook_op)" in text
    assert "door_hook_read_plan(g_hook_op," in text


@_TWINS
def test_no_read_is_given_the_flat_probe_macro_as_its_bound(source):
    text = _text(source)
    assert not re.search(r"(read_line_bounded|remaining_ms)\([^;]*DOOR_HOOK_READ_DEADLINE_MS", text)
    assert "DOOR_READ_DEADLINE_FOR_MODE_MS" not in text


@_TWINS
def test_the_twin_macros_equal_the_shared_header_bounds(source):
    header = (DOOR_POSIX_C.parent / "door_core.h").read_text(encoding="utf-8")
    text = _text(source)
    assert _define(text, "DOOR_HOOK_READ_DEADLINE_MS") == _define(header, "DOOR_HOOK_PROBE_MS")
    assert _define(text, "DOOR_HOOK_SUBMIT_READ_DEADLINE_MS") == _define(header, "DOOR_HOOK_LIVE_READ_MS")


@_TWINS
def test_both_submit_ops_get_the_live_bound_through_the_shared_classifier(source):
    text = _text(source)
    deadline = text[text.index("static int door_hook_read_deadline_ms(void) {"):]
    deadline = deadline[: deadline.index("\n}\n")]
    assert "door_hook_op_is_submit(g_hook_op)" in deadline
    assert "DOOR_SUBMIT_ASK_OP" not in deadline
    core = (DOOR_POSIX_C.parent / "door_core.c").read_text(encoding="utf-8")
    first = core[core.index("int door_hook_first_read_ms(const char *op) {"):]
    assert "door_hook_op_is_submit(op)" in first[: first.index("\n}\n")]
    classifier = core[core.index("int door_hook_op_is_submit(const char *op) {"):]
    classifier = classifier[: classifier.index("\n}\n")]
    assert "DOOR_HOOK_OP_SUBMIT_ASK" in classifier and "DOOR_HOOK_OP_SUBMIT_BUG_BLITZ" in classifier


@_TWINS
def test_a_bug_blitz_submit_is_answered_by_its_advisory_before_any_spool_or_allow_envelope(source):
    text = _text(source)
    post = text[text.index("static int emit_hook_post_delivery(const char *full_detail) {"):]
    post = post[: post.index("\n}\n")]
    assert post.index("hook_op_is_submit_bug_blitz()") < post.index("spool_submit_ask(")
    assert post.index("emit_submit_bug_blitz_advisory()") < post.index("door_engine_failure_allow_envelope(")
    spool = text[text.index("static int spool_submit_ask("):]
    assert "hook_op_is_submit_ask()" in spool[: spool.index("\n}\n")]
    for predicate, kind in (("ask", "DOOR_SUBMISSION_ASK"), ("bug_blitz", "DOOR_SUBMISSION_BUG_BLITZ")):
        body = text[text.index(f"static int hook_op_is_submit_{predicate}(void) {{"):]
        assert kind in body[: body.index("\n}\n")]


def test_the_twins_answer_the_identical_bug_blitz_advisory():
    def macro(text: str, name: str) -> str:
        block = text[text.index(f"#define {name}"):]
        return "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', block[: block.index("\n\n")]))

    win, posix = _text(DOOR_WINDOWS_C), _text(DOOR_POSIX_C)
    advisory = macro(win, "DOOR_SUBMIT_BUG_BLITZ_ADVISORY")
    assert advisory == macro(posix, "DOOR_SUBMIT_BUG_BLITZ_ADVISORY") != ""
    assert "re-submit the identical call" in advisory and "state/scratch/bug-blitz" in advisory
    assert "permissionDecision" not in advisory and "guard not evaluated" not in advisory


def test_the_twins_answer_identical_static_submit_envelopes():
    def macro(text: str, name: str) -> str:
        block = text[text.index(f"#define {name}"):]
        return "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', block[: block.index("\n\n")]))

    win, posix = _text(DOOR_WINDOWS_C), _text(DOOR_POSIX_C)
    for name in ("DOOR_SUBMIT_UNSPOOLED_ADVISORY", "DOOR_SUBMIT_SPOOLED_ADVISORY", "DOOR_SUBMIT_UNSPOOLED_TOLD",
                 "DOOR_SUBMIT_SPOOLED_TOLD", "DOOR_SUBMIT_CUT_OFF_ADVISORY"):
        assert macro(win, name) == macro(posix, name) != ""


def test_the_windows_twin_probes_the_pipe_and_the_server_process():
    text = _text(DOOR_WINDOWS_C)
    assert "PeekNamedPipe(" in text and "GetNamedPipeServerProcessId(" in text
    assert "hook_pipe_open(pipe)" in text and "hook_engine_alive(pipe)" in text


def test_the_posix_twin_probes_the_socket_and_the_peer_process():
    text = _text(DOOR_POSIX_C)
    assert "MSG_PEEK" in text and "kill(peer, 0)" in text
    assert "hook_peer_open(fd)" in text and "hook_engine_alive(fd)" in text
