"""test_env_forwarding_set -- design-time gate pinning `door_env_set.h`
(the generated X-macro list both C door legs expand) to
`env_forwarding.FORWARDING_SET`, the Python-side SSOT.

Same shape as `contract.cockpit_schema.emit_schema`'s pin test: regenerate
the artifact in-memory from the declared data, diff the result byte-for-
byte against the COMMITTED file, and fail loud if they disagree. A
hand-edited `door_env_set.h` is caught the same way a hand-edited schema
JSON would be -- the failure message tells the fixer to regenerate, not to
patch the header by hand.

Spec backlink: docs/plans/2026-09-01-the-warm-door-forwards-a-declared-env-set.md
chunk C1.

Negative spec: this test does NOT parse or execute door.c/door_posix.c --
that each leg's X-macro expansion actually compiles is a C-build-time
concern, not this Python test's job.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.warm.env_forwarding import (
    BORROW,
    CALLER,
    FORWARDING_SET,
    OVERRIDE,
    REFUSE,
    EnvEntry,
    generate_header,
)

_HEADER_PATH = (
    Path(__file__).resolve().parents[1] / "door" / "door_env_set.h"
)


def test_committed_header_matches_generated_bytes():
    generated = generate_header().encode("utf-8")
    # CRLF-normalised: an autocrlf Windows checkout writes the working copy
    # with CRLF, which is not drift -- the committed blob is LF either way.
    committed = _HEADER_PATH.read_bytes().replace(b"\r\n", b"\n")
    assert committed == generated, (
        "door_env_set.h has drifted from env_forwarding.FORWARDING_SET -- "
        "regenerate it from generate_header() rather than hand-editing. "
        f"generated:\n{generated.decode('utf-8')}\n\n"
        f"committed:\n{committed.decode('utf-8')}"
    )


def test_header_carries_do_not_edit_banner():
    text = _HEADER_PATH.read_text(encoding="utf-8")
    assert "DO NOT EDIT" in text.splitlines()[0]
    assert "env_forwarding.py" in text.splitlines()[0]


def test_header_names_each_entry_exactly_once_as_a_token():
    text = _HEADER_PATH.read_text(encoding="utf-8")
    for entry in FORWARDING_SET:
        assert text.count(f"X({entry.name})") == 1, (
            f"{entry.name!r} must appear exactly once as an X(...) token "
            "in the generated header"
        )


def test_header_carries_no_mode_or_gate_data():
    text = _HEADER_PATH.read_text(encoding="utf-8")
    for mode in (BORROW, CALLER, REFUSE, OVERRIDE):
        assert mode not in text.split("*/", 1)[-1].split("/*")[0], (
            f"mode {mode!r} must not appear as C-facing data in the "
            "generated header -- mode dispatch is Python-side only"
        )


def test_forwarding_set_is_typed_name_mode_pairs():
    assert len(FORWARDING_SET) > 0
    for entry in FORWARDING_SET:
        assert isinstance(entry, EnvEntry)
        assert isinstance(entry.name, str) and entry.name
        assert entry.mode in (BORROW, CALLER, REFUSE, OVERRIDE)


def test_settings_home_is_the_sole_refuse_entry():
    refuse_entries = [e for e in FORWARDING_SET if e.mode == REFUSE]
    assert [e.name for e in refuse_entries] == ["COORDINATOR_SETTINGS_HOME"]


def test_override_entries_are_exactly_the_session_env_precedence_triple():
    from coordinator_core.session.core import CLAUDE_SESSION_ENV_PRECEDENCE

    override_entries = [e.name for e in FORWARDING_SET if e.mode == OVERRIDE]
    assert override_entries == list(CLAUDE_SESSION_ENV_PRECEDENCE)


def test_forwarding_set_is_exactly_the_named_entries():
    assert [e.name for e in FORWARDING_SET] == [
        "COORDINATOR_SETTINGS_HOME",
        "COORDINATOR_AGENT_PROVIDER",
        "COORDINATOR_AGENT_ROLE",
        "COORDINATOR_AGENT_WORKER",
        "COORDINATOR_PARENT_SESSION_ID",
        "COORDINATOR_WORKFLOW_AGENT_TYPE",
        "COORDINATOR_WORKFLOW_AGENT_LABEL",
        "COORDINATOR_SESSION_ID",
        "CLAUDE_SESSION_ID",
        "CLAUDE_CODE_SESSION_ID",
        "MACHINE_LOCAL_REGISTRY_DIR",
        "CLAUDE_HOME",
        "CLAUDE_PLUGIN_ROOT",
        "CLAUDE_CONFIG_DIR",
        "MACHINE_LOCAL_IMPL",
        "COORDINATOR_ROOT",
        "COORDINATOR_CONTENT_ROOT",
        "CLAUDE_PROJECT_DIR",
        # Execution locality: `env_locality`'s rung 0 is a per-caller fact and
        # the warm server's own environ belongs to its spawner.
        "CLAUDE_CODE_REMOTE",
        # Job mode: same per-caller-fact reasoning as CLAUDE_CODE_REMOTE.
        "COORDINATOR_JOB_MODE",
        # Agent-type host ladder: same per-caller-fact reasoning as
        # CLAUDE_CODE_REMOTE and COORDINATOR_JOB_MODE.
        "COORDINATOR_AGENT_TYPE_HOST",
        # Commit provenance detection names: per-caller facts.
        "CODEX_THREAD_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "GROK_SESSION_ID",
        "MUSE_SESSION_ID",
        "CLAUDECODE",
        "COORDINATOR_AGENT_VENDOR",
        "COORDINATOR_AGENT_MODEL",
        "COORDINATOR_AGENT_SESSION",
        # Status line render inputs: per-caller facts.
        "COLUMNS",
        "NO_COLOR",
        "COORDINATOR_STATUSLINE_GAUGE",
        "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE",
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
        "AGY_AUTO_COMPACT_WINDOW",
        "AGY_BRAIN_DIR",
        "ANTIGRAVITY_APP_DATA_DIR",
        "GROK_HOME",
        "CODEX_HOME",
        "VIBE_SESSION_ID",
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_AUTHOR_DATE",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "GIT_COMMITTER_DATE",
        "COORDINATOR_TEST_TURN",
    ]


def test_provenance_detection_names_are_caller_mode_and_match_the_detector():
    from coordinator_core.git import agent_provenance as ap

    modes = {e.name: e.mode for e in FORWARDING_SET}
    for name in (
        ap.CODEX_SESSION_ENV,
        ap.AGY_SESSION_ENV,
        ap.CLAUDE_ENV,
        ap.VENDOR_ENV,
        ap.MODEL_ENV,
        ap.SESSION_ENV,
    ):
        assert modes.get(name) == CALLER, name


def test_warm_server_spawned_with_codex_env_does_not_stamp_a_caller_lacking_it(monkeypatch):
    """The server's own os.environ belongs to its spawner: a caller whose wire omits
    CODEX_THREAD_ID must read no provenance; a caller that carries it reads its own."""
    from coordinator_core.git.agent_provenance import detect_agent_provenance
    from coordinator_core.warm.entry_seam import _environ_identity_borrow
    import os

    monkeypatch.setenv("CODEX_THREAD_ID", "spawner-thread")
    with _environ_identity_borrow({}, True, None):
        assert detect_agent_provenance(os.environ) is None
    with _environ_identity_borrow({"CODEX_THREAD_ID": "caller-thread"}, True, None):
        p = detect_agent_provenance(os.environ)
        assert p is not None and p.vendor == "codex" and p.session == "caller-thread"
    assert os.environ["CODEX_THREAD_ID"] == "spawner-thread"


def test_a_commit_is_never_the_server_spawners(monkeypatch):
    import os

    from coordinator_core.warm.entry_seam import _environ_identity_borrow

    monkeypatch.setenv("GIT_AUTHOR_NAME", "spawner")
    with _environ_identity_borrow({}, True, None):
        assert "GIT_AUTHOR_NAME" not in os.environ
    with _environ_identity_borrow({"GIT_AUTHOR_NAME": "caller"}, True, None):
        assert os.environ["GIT_AUTHOR_NAME"] == "caller"
    assert os.environ["GIT_AUTHOR_NAME"] == "spawner"


def test_c7_widened_machine_constant_names_are_borrow_mode():
    widened_names = {
        "CLAUDE_HOME",
        "CLAUDE_PLUGIN_ROOT",
        "CLAUDE_CONFIG_DIR",
        "MACHINE_LOCAL_IMPL",
        "COORDINATOR_ROOT",
        "COORDINATOR_CONTENT_ROOT",
    }
    by_name = {e.name: e.mode for e in FORWARDING_SET}
    assert widened_names <= set(by_name)
    for name in widened_names:
        assert by_name[name] == BORROW


def test_per_caller_facts_are_exactly_the_caller_mode_entries():
    """A per-caller fact inherited from the server's spawner answers every
    caller that omits it with a stranger's value -- pinned so a new
    per-caller name cannot land as BORROW by habit."""
    caller_entries = [e.name for e in FORWARDING_SET if e.mode == CALLER]
    assert caller_entries == [
        "COORDINATOR_AGENT_PROVIDER",
        "COORDINATOR_AGENT_ROLE",
        "COORDINATOR_AGENT_WORKER",
        "COORDINATOR_PARENT_SESSION_ID",
        "COORDINATOR_WORKFLOW_AGENT_TYPE",
        "COORDINATOR_WORKFLOW_AGENT_LABEL",
        "CLAUDE_PROJECT_DIR",
        "CLAUDE_CODE_REMOTE",
        "COORDINATOR_JOB_MODE",
        "COORDINATOR_AGENT_TYPE_HOST",
        "CODEX_THREAD_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "GROK_SESSION_ID",
        "MUSE_SESSION_ID",
        "CLAUDECODE",
        "COORDINATOR_AGENT_VENDOR",
        "COORDINATOR_AGENT_MODEL",
        "COORDINATOR_AGENT_SESSION",
        "COLUMNS",
        "NO_COLOR",
        "COORDINATOR_STATUSLINE_GAUGE",
        "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE",
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
        "AGY_AUTO_COMPACT_WINDOW",
        "AGY_BRAIN_DIR",
        "ANTIGRAVITY_APP_DATA_DIR",
        "GROK_HOME",
        "CODEX_HOME",
        "VIBE_SESSION_ID",
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_AUTHOR_DATE",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "GIT_COMMITTER_DATE",
        "COORDINATOR_TEST_TURN",
    ]


def test_claude_pid_is_never_an_entry():
    assert "CLAUDE_PID" not in [e.name for e in FORWARDING_SET]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
