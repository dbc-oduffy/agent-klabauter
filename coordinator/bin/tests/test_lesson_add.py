"""test_lesson_add.py — delegation and dedup pre-check tests for coordinator-lesson-add.

Tests (AC3, AC6 from strang-08 plan):
  AC3  coordinator-lesson-add inherits native routing via subprocess delegation
       to coordinator-queue-append; wrapper-layer dedup pre-check (contract pt 3)
       is still load-bearing and unchanged.
  AC6  Grep-gate asserting delegation and dedup structure intact; no independent
       routing gate added to lesson-add.

Native routing inheritance is transitive: lesson-add subprocess-calls
coordinator-queue-append, which (after C2) routes through cc_invoke to
queue.append when the seam is present. lesson-add itself holds no routing gate
and does not import cc_invoke — the gate lives in queue-append.

Converted from a hand-rolled unittest runner to collectable pytest functions.

Run: python3 -m pytest coordinator/bin/tests/test_lesson_add.py

Spec backlink: coordinator-content-repo:pln-strang-08-arm-the-doe-queue-fa-36567b § C3
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.complete

import importlib.machinery
import importlib.util
import io
import os
import unittest.mock
from pathlib import Path

# ---------------------------------------------------------------------------
# Path setup — locate CLI relative to this test file
# test file: coordinator/bin/tests/test_lesson_add.py
# CLI:       coordinator/bin/coordinator-lesson-add
# ---------------------------------------------------------------------------
_TESTS_DIR = Path(__file__).resolve().parent
_BIN_DIR = _TESTS_DIR.parent
_CLI_PATH = _BIN_DIR / "coordinator-lesson-add.py"

# Load the CLI as a Python module for unit testing.
# The sh/python trampoline header (''''exec...) is inert when imported as Python.
_loader = importlib.machinery.SourceFileLoader("coordinator_lesson_add", str(_CLI_PATH))
_spec = importlib.util.spec_from_loader("coordinator_lesson_add", _loader)
_cli_mod = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
_loader.exec_module(_cli_mod)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_MINIMAL_ARGS = [
    "coordinator-lesson-add",          # sys.argv[0] — program name
    "--title", "Test lesson about foobar pattern usage",
    "--body", "Test lesson body prose",
    "--scope", "project",
]


def _invoke(*extra_args: str) -> int:
    """Invoke main() with patched sys.argv; return the exit code."""
    argv = list(_MINIMAL_ARGS) + list(extra_args)
    with unittest.mock.patch("sys.argv", argv):
        try:
            rc = _cli_mod.main()
            return int(rc) if rc is not None else 0
        except SystemExit as exc:
            return int(exc.code) if exc.code is not None else 0


def _run_double(returncode: int = 0, stderr=None):
    """A `subprocess.run` double that answers the locator's probes and the
    delegation separately.

    `main()` resolves its child through `_queue_append_locator.find_cli_cmd`
    (since 6afa6df8d5, which retired this CLI's own `_QUEUE_APPEND` constant
    and hand-rolled interpreter resolution). That locator spawns a `--help`
    liveness probe per candidate before committing to one, so a blanket
    `return_value` both mis-answers those probes and buries the one spawn
    under test among them. A two-element probe argv is a bare-PATH candidate,
    refused here as it is on a box where the sibling is not on Windows PATH;
    a three-element argv is the interpreter+sibling candidate the locator
    falls through to, which is accepted. Anything else is the delegation and
    carries the caller's `returncode`.
    """
    delegation = unittest.mock.MagicMock()
    delegation.returncode = returncode
    delegation.stderr = stderr

    def _dispatch(cmd, *args, **kwargs):
        if len(cmd) > 1 and cmd[-1] == "--help":
            probe = unittest.mock.MagicMock()
            probe.returncode = 0 if len(cmd) == 3 else 1
            return probe
        return delegation

    return unittest.mock.MagicMock(side_effect=_dispatch)


def _delegation_call(mock_run):
    """The one non-probe call — the spawn of coordinator-queue-append.

    Asserts there is exactly one: the wrapper delegates once or not at all.
    """
    calls = [c for c in mock_run.call_args_list if c[0][0][-1] != "--help"]
    assert len(calls) == 1, (
        f"expected exactly one delegation spawn, got {len(calls)}: {calls}"
    )
    return calls[0]


# ---------------------------------------------------------------------------
# AC3 — delegation: subprocess is invoked with coordinator-queue-append
#
# This is the native routing inheritance path: queue-append (C2-armed) routes
# through cc_invoke to queue.append when the seam is present. lesson-add
# inherits that routing automatically through its subprocess call — no gate
# of its own.
# ---------------------------------------------------------------------------


def test_subprocess_called_with_queue_append():
    """AC3: subprocess.run is called with coordinator-queue-append as the target."""
    mock_run = _run_double(returncode=0)

    with (
        unittest.mock.patch.object(_cli_mod, "_dedup_check", return_value=[]),
        unittest.mock.patch("subprocess.run", mock_run),
    ):
        rc = _invoke()

    assert rc == 0
    cmd = _delegation_call(mock_run)[0][0]
    # cmd = [*find_cli_cmd(...), "--schema", "lessons", ...]
    assert any(
        os.path.basename(part).startswith("coordinator-queue-append") for part in cmd
    ), "coordinator-queue-append must be the subprocess delegation target"


def test_subprocess_cmd_starts_with_interpreter():
    """AC3: delegation runs queue-append as Python, never as a bare exec.

    The interpreter prefix is `_queue_append_locator.find_cli_cmd`'s output,
    not something this CLI derives: the locator falls through to
    interpreter+sibling exactly when no bare-PATH candidate answers `--help`,
    which is the Windows case (CreateProcess cannot launch an extensionless
    script — WinError 193). `_run_double` reproduces that fall-through, so
    what is asserted here is that the resolved prefix reaches argv verbatim.
    """
    mock_run = _run_double(returncode=0)

    with (
        unittest.mock.patch.object(_cli_mod, "_dedup_check", return_value=[]),
        unittest.mock.patch("subprocess.run", mock_run),
    ):
        _invoke()

    cmd = _delegation_call(mock_run)[0][0]
    interpreter_path = cmd[0]
    assert "python" in interpreter_path.lower(), (
        "cmd[0] must be a Python interpreter — ensures subprocess runs queue-append as Python"
    )


def test_subprocess_cmd_includes_schema_lessons():
    """AC3: delegation passes --schema lessons to coordinator-queue-append."""
    mock_run = _run_double(returncode=0)

    with (
        unittest.mock.patch.object(_cli_mod, "_dedup_check", return_value=[]),
        unittest.mock.patch("subprocess.run", mock_run),
    ):
        _invoke()

    cmd = _delegation_call(mock_run)[0][0]
    assert "--schema" in cmd, "--schema flag must be in the delegation command"
    schema_idx = cmd.index("--schema")
    assert cmd[schema_idx + 1] == "lessons", "--schema value must be 'lessons'"


def test_subprocess_cmd_passes_through_title_and_body():
    """AC3: --title and --body are forwarded to coordinator-queue-append."""
    mock_run = _run_double(returncode=0)

    with (
        unittest.mock.patch.object(_cli_mod, "_dedup_check", return_value=[]),
        unittest.mock.patch("subprocess.run", mock_run),
    ):
        _invoke()

    cmd = _delegation_call(mock_run)[0][0]
    assert "--title" in cmd, "--title must be forwarded to queue-append"
    assert "--body" in cmd, "--body must be forwarded to queue-append"
    title_idx = cmd.index("--title")
    assert cmd[title_idx + 1] == "Test lesson about foobar pattern usage", (
        "title value must be forwarded verbatim"
    )


def test_exit_code_propagated_from_queue_append():
    """AC3: subprocess returncode from coordinator-queue-append is propagated."""
    mock_run = _run_double(returncode=2, stderr=b"")

    with (
        unittest.mock.patch.object(_cli_mod, "_dedup_check", return_value=[]),
        unittest.mock.patch("subprocess.run", mock_run),
        unittest.mock.patch("sys.stderr", io.StringIO()),
    ):
        rc = _invoke()

    assert rc == 2, "returncode from coordinator-queue-append must be propagated"


# ---------------------------------------------------------------------------
# AC3 — dedup: wrapper-layer pre-check fires and blocks delegation on duplicate
#
# queue.append (the native op) is write-always — no dedup at the op level.
# The wrapper-layer dedup check in lesson-add is therefore load-bearing and
# must not be removed or bypassed.
# ---------------------------------------------------------------------------


def _write_lesson_yaml(directory: str, title: str) -> str:
    """Write a minimal lesson YAML with the given title into directory."""
    path = os.path.join(directory, "2026-01-01T00-00-00Z-existing.yaml")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f'title: "{title}"\n')
        fh.write("body: existing lesson body\n")
    return path


def test_duplicate_rejected_before_delegation(tmp_path):
    """AC3: duplicate title exits nonzero and subprocess.run is NOT called."""
    tmpdir = str(tmp_path)
    # Existing lesson with identical title to _MINIMAL_ARGS --title
    _write_lesson_yaml(tmpdir, "Test lesson about foobar pattern usage")

    with (
        unittest.mock.patch.object(_cli_mod, "_lessons_dir", return_value=tmpdir),
        unittest.mock.patch("subprocess.run") as mock_run,
        unittest.mock.patch("sys.stderr", io.StringIO()),
    ):
        rc = _invoke()

    assert rc == 1, "duplicate title must exit 1"
    mock_run.assert_not_called()


def test_duplicate_emits_possible_duplicate_to_stderr(tmp_path):
    """AC3: dedup pre-check emits 'possible duplicate' message to stderr."""
    tmpdir = str(tmp_path)
    _write_lesson_yaml(tmpdir, "Test lesson about foobar pattern usage")

    captured_err = io.StringIO()
    with (
        unittest.mock.patch.object(_cli_mod, "_lessons_dir", return_value=tmpdir),
        unittest.mock.patch("subprocess.run"),
        unittest.mock.patch("sys.stderr", captured_err),
    ):
        _invoke()

    assert "possible duplicate" in captured_err.getvalue(), (
        "must emit 'possible duplicate' message when dedup match found"
    )


def test_force_flag_bypasses_dedup_and_delegates(tmp_path):
    """AC3: --force bypasses the dedup pre-check and proceeds to delegation."""
    mock_run = _run_double(returncode=0)

    tmpdir = str(tmp_path)
    _write_lesson_yaml(tmpdir, "Test lesson about foobar pattern usage")

    with (
        unittest.mock.patch.object(_cli_mod, "_lessons_dir", return_value=tmpdir),
        unittest.mock.patch("subprocess.run", mock_run),
    ):
        rc = _invoke("--force")

    assert rc == 0, "--force must bypass dedup and succeed"
    _delegation_call(mock_run)


def test_no_duplicate_delegates_normally(tmp_path):
    """AC3: when no duplicate exists, delegation proceeds without obstruction."""
    mock_run = _run_double(returncode=0)

    tmpdir = str(tmp_path)
    # Existing lesson with a completely different title — 0% overlap
    _write_lesson_yaml(tmpdir, "Totally different xyz topic abc 123")

    with (
        unittest.mock.patch.object(_cli_mod, "_lessons_dir", return_value=tmpdir),
        unittest.mock.patch("subprocess.run", mock_run),
    ):
        rc = _invoke()

    assert rc == 0
    _delegation_call(mock_run)


def test_below_threshold_no_match(tmp_path):
    """AC3 boundary: overlap below 60% threshold must not block delegation.

    New title tokens: {test, lesson, about, foobar, pattern, usage} (6 tokens).
    Existing title tokens: {test, lesson, about, routing, unique, words} (6 tokens).
    Intersection = {test, lesson, about} = 3; overlap = 3/6 = 0.50 < 0.60 → no match.
    Threshold boundary coverage.
    """
    mock_run = _run_double(returncode=0)

    tmpdir = str(tmp_path)
    _write_lesson_yaml(tmpdir, "Test lesson about routing unique words")

    with (
        unittest.mock.patch.object(_cli_mod, "_lessons_dir", return_value=tmpdir),
        unittest.mock.patch("subprocess.run", mock_run),
    ):
        rc = _invoke()

    assert rc == 0, "below-threshold overlap must not block delegation"
    _delegation_call(mock_run)


def test_at_threshold_blocks_delegation(tmp_path):
    """AC3 boundary: overlap at or above 60% threshold must block delegation.

    New title tokens: {test, lesson, about, foobar, pattern, usage} (6 tokens).
    Existing title tokens: {test, lesson, about, foobar, pattern, other} (6 tokens).
    Intersection = {test, lesson, about, foobar, pattern} = 5; overlap = 5/6 ≈ 0.83 ≥ 0.60 → match.
    Threshold boundary coverage.
    """
    tmpdir = str(tmp_path)
    _write_lesson_yaml(tmpdir, "Test lesson about foobar pattern other")

    with (
        unittest.mock.patch.object(_cli_mod, "_lessons_dir", return_value=tmpdir),
        unittest.mock.patch("subprocess.run") as mock_run,
        unittest.mock.patch("sys.stderr", io.StringIO()),
    ):
        rc = _invoke()

    assert rc == 1, "at-threshold overlap must block delegation"
    mock_run.assert_not_called()


def test_empty_lessons_dir_delegates_normally(tmp_path):
    """AC3: empty lessons directory → no dedup match → delegation proceeds."""
    mock_run = _run_double(returncode=0)

    tmpdir = str(tmp_path)
    with (
        unittest.mock.patch.object(_cli_mod, "_lessons_dir", return_value=tmpdir),
        unittest.mock.patch("subprocess.run", mock_run),
    ):
        rc = _invoke()

    assert rc == 0
    _delegation_call(mock_run)


# ---------------------------------------------------------------------------
# _lessons_dir meta-repo routing — bug-backlog/2026-07-06-lesson-add-dedup-scans-wrong-dir
#
# _lessons_dir must route to <agent-klabauter>/state/lessons when cwd is the meta-repo.
#
# Bug: without this routing, cwd=~/.claude causes the dedup scan to look in
# ~/.claude/state/lessons while coordinator-queue-append writes to
# <agent-klabauter>/state/lessons — the dedup check silently misses existing entries.
#
# Fix: _lessons_dir aligns with queue-append._output_path else-branch
# (stop-the-rot meta-repo routing).
#
# Real-env/integration companion: test_coordinator_lesson_add_meta_routing.py
# drives this same branch through a real git repo + real env vars instead of
# mocking _git_root/_claude_home/_agent_klabauter_root — see that file's docstring for
# what it covers beyond this mocked suite.
#
# Spec backlink: state/bug-backlog/2026-07-06-lesson-add-dedup-scans-wrong-dir-in-meta.yaml
# ---------------------------------------------------------------------------


def test_meta_repo_routes_to_agent_klabauter():
    """When git root == ~/.claude, _lessons_dir returns <agent-klabauter>/state/lessons."""
    fake_home = "/fake/dot-claude"
    fake_agent_klabauter = "/fake/agent-klabauter"

    with (
        unittest.mock.patch.object(_cli_mod, "_git_root", return_value=fake_home),
        unittest.mock.patch.object(_cli_mod, "_claude_home", return_value=fake_home),
        unittest.mock.patch.object(_cli_mod, "_agent_klabauter_root", return_value=fake_agent_klabauter),
    ):
        result = _cli_mod._lessons_dir()

    expected = os.path.join(fake_agent_klabauter, "state", "lessons")
    assert result == expected, (
        f"meta-repo cwd must route dedup scan to agent-klabauter, got {result!r}"
    )


def test_sibling_repo_routes_to_git_root():
    """When git root != ~/.claude, _lessons_dir returns <git-root>/state/lessons."""
    fake_home = "/fake/dot-claude"
    fake_git_root = "/fake/sibling-repo"

    with (
        unittest.mock.patch.object(_cli_mod, "_git_root", return_value=fake_git_root),
        unittest.mock.patch.object(_cli_mod, "_claude_home", return_value=fake_home),
    ):
        result = _cli_mod._lessons_dir()

    expected = os.path.join(fake_git_root, "state", "lessons")
    assert result == expected, (
        f"sibling-repo cwd must route dedup scan to git root, got {result!r}"
    )


def test_meta_repo_unresolvable_agent_klabauter_falls_back():
    """When meta-repo and agent-klabauter is unresolvable, falls back to git-root path (degrades gracefully)."""
    fake_home = "/fake/dot-claude"
    captured_err = io.StringIO()

    with (
        unittest.mock.patch.object(_cli_mod, "_git_root", return_value=fake_home),
        unittest.mock.patch.object(_cli_mod, "_claude_home", return_value=fake_home),
        unittest.mock.patch.object(_cli_mod, "_agent_klabauter_root", return_value=None),
        unittest.mock.patch("sys.stderr", captured_err),
    ):
        result = _cli_mod._lessons_dir()

    # Fallback: git-root path (~/dot-claude/state/lessons)
    expected = os.path.join(fake_home, "state", "lessons")
    assert result == expected, (
        "unresolvable agent-klabauter must degrade gracefully to git-root path"
    )
    assert "the coordinator engine was not found" in captured_err.getvalue(), (
        "unresolvable agent-klabauter must emit a warning to stderr"
    )


def test_env_override_takes_precedence_over_meta_repo_routing():
    """QUEUE_APPEND_OUTPUT_ROOT env var wins over meta-repo routing."""
    fake_home = "/fake/dot-claude"
    fake_override = "/fake/override-root"

    with (
        unittest.mock.patch.dict(
            os.environ, {_cli_mod._QUEUE_APPEND_OUTPUT_ROOT_ENV: fake_override}
        ),
        unittest.mock.patch.object(_cli_mod, "_git_root", return_value=fake_home),
        unittest.mock.patch.object(_cli_mod, "_claude_home", return_value=fake_home),
    ):
        result = _cli_mod._lessons_dir()

    expected = os.path.join(fake_override, "state", "lessons")
    assert result == expected, (
        "QUEUE_APPEND_OUTPUT_ROOT override must win over meta-repo routing"
    )


# ---------------------------------------------------------------------------
# AC6 — grep-gate: delegation structure intact; no independent routing gate
#
# The negative-spec assertion (no cc_invoke import) is the key invariant:
# lesson-add must NOT gain an independent arming site — native routing is
# inherited transitively through the subprocess delegation, not directly
# wired in lesson-add.
# ---------------------------------------------------------------------------


def _source() -> str:
    return _CLI_PATH.read_text(encoding="utf-8")


def test_queue_append_delegation_present():
    """Grep-gate: _QUEUE_APPEND constant and subprocess delegation are present."""
    source = _source()
    assert "_QUEUE_APPEND" in source, (
        "_QUEUE_APPEND must be present — it is the subprocess delegation target"
    )
    assert "subprocess.run(" in source, (
        "subprocess.run must be present for delegation to coordinator-queue-append"
    )


def test_dedup_check_call_present():
    """Grep-gate: _dedup_check() call is in main() — wrapper-layer dedup is load-bearing."""
    assert "_dedup_check(" in _source(), (
        "_dedup_check() call must be present in coordinator-lesson-add"
    )


def test_no_independent_routing_gate():
    """AC3/AC6: coordinator-lesson-add must NOT have an independent cc_invoke routing gate.

    Native routing is inherited transitively through the subprocess delegation to
    coordinator-queue-append. Adding a routing gate here would be a wrong second
    arming site — the gate lives in queue-append, not here.

    Narrowed (2026-08-15): this originally forbade any "cc_invoke" reference at
    all, which also caught `from cc_invoke import require_engine_on_path` — the
    sys.path bootstrap helper added deliberately in 9b979ee5f (2026-08-12) to
    fix a real critical-path failure on the mirror-resolved install (the CLI's
    dedup pre-check imports coordinator_core, which needs the engine root on
    sys.path first). That helper is the same bootstrap used by ~45 other
    coordinator/bin/ CLIs and is unrelated to routing — the actual routing
    gate this test guards against is `from cc_invoke import route`
    (coordinator-queue-append's own pattern, aliased `_cc_route`). Narrow the
    assertion to that specific import shape so the legitimate bootstrap import
    stays allowed while a real second arming site is still caught.
    """
    source = _source()
    assert "from cc_invoke import route" not in source, (
        "coordinator-lesson-add must not import cc_invoke.route — no independent routing gate"
    )
    assert "_cc_route" not in source, (
        "cc_invoke's route()/_cc_route seam must not be referenced in coordinator-lesson-add"
    )


def test_no_legacy_fn_defined():
    """AC3: coordinator-lesson-add defines no legacy_fn closure (no own write core).

    Unlike queue-append and lesson-promote, lesson-add has no write core of its own.
    The entire write is delegated to queue-append. There is no legacy_fn in lesson-add.
    """
    assert "def legacy_fn(" not in _source(), (
        "coordinator-lesson-add must not define legacy_fn — it has no own write core"
    )


def test_no_retired_transport():
    """AC9: coordinator-lesson-add must not reference retired transport patterns.

    Narrowed scope, reaffirmed (2026-08-18, plan C19): these four patterns name
    exactly what DR-315 (§3.1, §3.2, §5) confirms stays DR-215-retired even after
    the Windows named-pipe transport (C14/C15 of
    docs/plans/2026-08-16-one-engine-for-the-whole-box.md) lands — the UDS/HTTP
    coordinator_core.client seam, the AF_UNIX socket primitive, the IPC auth-token
    matrix, and a three-state router label. A named pipe is none of these: DR-315
    §3.1 calls it "a different transport shape" than either D1 name (UDS/HTTP),
    §5 confirms no AF_UNIX socket exists on Windows to leak, and §3.2 keeps the
    token matrix vacated. lesson-add itself has no independent routing gate (see
    test_no_independent_routing_gate above) and inherits transport choice
    transitively through queue-append, so this pin does not need widening for the
    pipe transport to stay caught if it were ever wrongly wired in here directly —
    the bare-string check already catches any of the four retired patterns
    appearing anywhere in this CLI's source, by name, regardless of shape.
    Spec backlink: docs/plans/2026-08-16-one-engine-for-the-whole-box.md § C19.
    """
    source = _source()
    for pattern in ("coordinator_core.client", "AF_UNIX", "auth_token", "three-state"):
        assert pattern not in source, (
            f"retired transport pattern '{pattern}' must not appear in coordinator-lesson-add"
        )


# ---------------------------------------------------------------------------
# Child identity — the delegation must not hand the child an inherited id
#
# This CLI is a CONSUMES_MANIFEST member that `workstream_complete.apply` loads
# and runs IN-PROCESS, which puts it inside the warm server whenever the
# ceremony came through the warm door. The delegation below is the one leg that
# leaves that process, and an inherited environment names the SERVER's spawner
# rather than the session being served: measured live 2026-08-30, the child
# wrote a lesson and touch-recorded it under a live peer, after which the
# strict-scope guard refused the author's own commit
# (state/bug-backlog/2026-08-30-the-warm-engine-touch-records-a-session-
# 9c5555208afd.yaml).
# ---------------------------------------------------------------------------


def test_delegation_passes_an_explicit_child_environment():
    """The spawn must be given `env=` — inheritance is the defect itself."""
    mock_result = unittest.mock.MagicMock()
    mock_result.returncode = 0

    with (
        unittest.mock.patch.object(_cli_mod, "_dedup_check", return_value=[]),
        unittest.mock.patch("subprocess.run", return_value=mock_result) as mock_run,
    ):
        _invoke()

    assert "env" in mock_run.call_args.kwargs, (
        "coordinator-queue-append must be spawned with an explicit env; without "
        "one it inherits the warm server's identity vars and files this "
        "session's writes under the server's spawner"
    )


def test_delegation_carries_the_served_session_not_the_servers_spawner(monkeypatch):
    """Warm: the env names a peer, the request names its caller — the caller wins."""
    from coordinator_core.session import core as _session_core
    from coordinator_core.warm.entry_seam import per_request_state

    caller = "a73e6ebf-3a04-472c-80f6-5b38c7cd9889"
    spawner = "8f4cecbf-8ae6-4be9-bb3a-c7aa1b0a63d2"
    for var in _session_core.SESSION_ENV_PRECEDENCE:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_SESSION_ID", spawner)

    mock_result = unittest.mock.MagicMock()
    mock_result.returncode = 0

    with (
        unittest.mock.patch.object(_cli_mod, "_dedup_check", return_value=[]),
        unittest.mock.patch("subprocess.run", return_value=mock_result) as mock_run,
    ):
        with per_request_state(session_id=caller, warm_served=True, isolated=True):
            _invoke()

    child_env = mock_run.call_args.kwargs["env"]
    # Legacy Claude slots carry the caller; native vendor slots (CODEX_THREAD_ID
    # etc.) are never manufactured, only dropped, so none may name the spawner.
    for var in _session_core.CLAUDE_SESSION_ENV_PRECEDENCE:
        assert child_env.get(var) == caller, f"{var} must name the served session"
    for var in _session_core.NATIVE_SESSION_ENV_PRECEDENCE:
        assert child_env.get(var) in (None, caller), f"{var} must not name a stranger"


# ---------------------------------------------------------------------------
# `sibling_only` gate on the delegated child (locator-door leak) — 2026-09-21
#
# A bare `coordinator-queue-append` on PATH resolves to the shared warm-door
# binary, whose JSON-RPC payload carries argv and cwd and NO env — a
# QUEUE_APPEND_OUTPUT_ROOT this process is honouring for its own dedup scan
# never reaches a door-routed child, which then writes under the resident
# server's own environment instead of the test sandbox
# (state/bug-backlog/2026-08-31-lesson-add-reports-duplicates-of-files-that-
# do-not-exist.yaml's `dedupe_finding`). `coordinator-harvest-deferrals.py`
# already carries the fix for the sibling `LESSON_PROMOTE_OUTBOX_ROOT` leak;
# this pins the same behavior here.
# ---------------------------------------------------------------------------


def test_child_pinned_to_tree_under_active_isolation_redirect(monkeypatch):
    """Under PYTEST_CURRENT_TEST + QUEUE_APPEND_OUTPUT_ROOT, the delegated
    child must be resolved sibling-only — never the PATH-resolved door."""
    import _queue_append_locator

    monkeypatch.setenv("PYTEST_CURRENT_TEST", "isolation-redirect-test")
    monkeypatch.setenv(_cli_mod._QUEUE_APPEND_OUTPUT_ROOT_ENV, "/fake/override-root")

    mock_result = unittest.mock.MagicMock()
    mock_result.returncode = 0

    with (
        unittest.mock.patch.object(_cli_mod, "_dedup_check", return_value=[]),
        unittest.mock.patch.object(
            _queue_append_locator, "find_cli_cmd",
            return_value=["python3", str(_BIN_DIR / "coordinator-queue-append.py")],
        ) as mock_find,
        unittest.mock.patch("subprocess.run", return_value=mock_result),
    ):
        _invoke()

    assert mock_find.call_args.kwargs.get("sibling_only") is True, (
        "an active isolation redirect must pin the child to this tree's "
        "source, or the redirect silently never reaches it"
    )


def test_child_not_pinned_without_isolation_redirect(monkeypatch):
    """No QUEUE_APPEND_OUTPUT_ROOT set → the door stays the resolution
    target (live dispatch must not be routed to the source checkout)."""
    import _queue_append_locator

    monkeypatch.delenv(_cli_mod._QUEUE_APPEND_OUTPUT_ROOT_ENV, raising=False)

    mock_result = unittest.mock.MagicMock()
    mock_result.returncode = 0

    with (
        unittest.mock.patch.object(_cli_mod, "_dedup_check", return_value=[]),
        unittest.mock.patch.object(
            _queue_append_locator, "find_cli_cmd",
            return_value=["python3", str(_BIN_DIR / "coordinator-queue-append.py")],
        ) as mock_find,
        unittest.mock.patch("subprocess.run", return_value=mock_result),
    ):
        _invoke()

    assert mock_find.call_args.kwargs.get("sibling_only") is False, (
        "a live invocation with no redirect set must keep resolving through "
        "the door"
    )


def test_child_cli_must_come_from_tree_predicate(monkeypatch):
    """Direct unit coverage on the gate: both PYTEST_CURRENT_TEST and a
    non-empty QUEUE_APPEND_OUTPUT_ROOT are required to pin the tree."""
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv(_cli_mod._QUEUE_APPEND_OUTPUT_ROOT_ENV, raising=False)
    assert _cli_mod._child_cli_must_come_from_tree() is False, (
        "no redirect and no test marker: must not pin"
    )

    monkeypatch.setenv(_cli_mod._QUEUE_APPEND_OUTPUT_ROOT_ENV, "/fake/override-root")
    assert _cli_mod._child_cli_must_come_from_tree() is False, (
        "a redirect inherited outside a test run must not pin the tree — "
        "mirrors _isolation_root's own gate"
    )

    monkeypatch.setenv("PYTEST_CURRENT_TEST", "predicate-test")
    assert _cli_mod._child_cli_must_come_from_tree() is True, (
        "redirect + test marker together must pin the tree"
    )

    monkeypatch.delenv(_cli_mod._QUEUE_APPEND_OUTPUT_ROOT_ENV, raising=False)
    assert _cli_mod._child_cli_must_come_from_tree() is False, (
        "test marker alone, with no redirect, must not pin"
    )


# ---------------------------------------------------------------------------
# Child-stderr relay on the warm (no-fd) leg — 2026-09-01
#
# `no_console_passthrough_kwargs()` hands the child real fds, but its own
# docstring exempts "a captured-object stream [with] no fd at all", which
# degrades to plain inheritance. This CLI runs IN-PROCESS inside the warm
# server via `workstream_complete.apply`, which is exactly that shape -- so a
# child failure printed into the warm server's streams and the caller saw only
# `coordinator-queue-append exited 2`.
#
# Source: cross-repo/inbox/2026-09-01-example-game-repo-em-close-ceremony-engine-
# defects-seven.md defect 4 (symptom) + 2026-09-01-example-retrieval-repo-em-ceremony-
# engine-defects-second-repo-confirmation.md (mechanism).
# ---------------------------------------------------------------------------


def _run_with_stdio(passthrough_kwargs, child_stderr, returncode):
    """Invoke main() with `no_console_passthrough_kwargs` stubbed to a given
    shape, capturing what the wrapper writes to its own stderr."""
    mock_result = unittest.mock.MagicMock()
    mock_result.returncode = returncode
    mock_result.stderr = child_stderr

    # `find_cli_cmd` is stubbed because its interpreter resolution is
    # environment-dependent and returns None on boxes whose `sys.executable`
    # is `python3.exe` -- which short-circuits `main()` at "no python
    # interpreter resolvable" long before the spawn these tests are about.
    # (That same resolution already fails 7 pre-existing tests in this file on
    # such a box; it is not what is under test here.)
    import _queue_append_locator

    captured = io.StringIO()
    with (
        unittest.mock.patch.object(_cli_mod, "_dedup_check", return_value=[]),
        unittest.mock.patch.object(
            _queue_append_locator, "find_cli_cmd",
            return_value=["python3", str(_BIN_DIR / "coordinator-queue-append.py")],
        ),
        unittest.mock.patch("subprocess.run", return_value=mock_result) as mock_run,
        unittest.mock.patch(
            "coordinator_core.win_portability.no_console_passthrough_kwargs",
            return_value=dict(passthrough_kwargs),
        ),
        unittest.mock.patch("sys.stderr", captured),
    ):
        rc = _invoke()
    return rc, captured.getvalue(), mock_run


def test_no_fd_leg_pipes_and_relays_child_stderr():
    """The warm-server shape: no `stderr` fd to inherit, so the wrapper must
    capture the child's stderr and re-emit it in its own message."""
    import subprocess as _sp

    rc, emitted, mock_run = _run_with_stdio(
        {},  # no stdout/stderr keys == no usable fd, the degradation case
        b"argument --body must not contain a newline\n",
        2,
    )

    assert rc == 2
    assert mock_run.call_args.kwargs["stderr"] is _sp.PIPE, (
        "with no fd to pass through, the child's stderr must be PIPEd, "
        "not inherited into the warm server's streams"
    )
    assert "coordinator-queue-append exited 2" in emitted
    assert "argument --body must not contain a newline" in emitted, (
        "the child's own diagnosis is the whole point -- this is the line "
        "example-game-repo-em never saw"
    )


def test_real_fd_leg_keeps_passthrough_and_does_not_pipe():
    """The interactive shape: a real fd exists, so passthrough is preserved
    and the wrapper adds no PIPE (live streaming is not sacrificed)."""
    rc, emitted, mock_run = _run_with_stdio(
        {"stdout": 1, "stderr": 2},
        None,
        2,
    )

    assert rc == 2
    assert mock_run.call_args.kwargs["stderr"] == 2
    assert "coordinator-queue-append exited 2" in emitted
    # Nothing was captured on this leg, so nothing is re-emitted -- the child
    # already wrote straight to the operator's terminal.
    assert "stderr:" not in emitted


def test_success_relays_nothing_and_returns_zero():
    rc, emitted, _ = _run_with_stdio({}, b"", 0)
    assert rc == 0
    assert emitted == ""


def test_success_relays_child_stdout_artifact_path_when_piped():
    """Fileno-less leg (this CLI running in-process under `workstream_
    complete.apply`'s `redirect_stdout` capture): `no_console_passthrough_
    kwargs` routes the delegated `coordinator-queue-append` spawn's stdout
    through `subprocess.PIPE`, and `coordinator-queue-append` prints the
    path it wrote on success. `main()` must re-print that captured text on
    its own stdout so the apply report's progress line can name the
    artifact a lesson-add directive wrote instead of only its exit code
    (state/bug-backlog/2026-08-31-a-lesson-loss-is-unauditable-the-apply-
    r-21ac0862a751.yaml)."""
    import subprocess as _sp

    written_path = "state/lessons/2026-09-21-some-lesson-title.yaml"
    mock_result = unittest.mock.MagicMock()
    mock_result.returncode = 0
    mock_result.stdout = (written_path + "\n").encode("utf-8")

    import _queue_append_locator

    captured_out = io.StringIO()
    with (
        unittest.mock.patch.object(_cli_mod, "_dedup_check", return_value=[]),
        unittest.mock.patch.object(
            _queue_append_locator, "find_cli_cmd",
            return_value=["python3", str(_BIN_DIR / "coordinator-queue-append.py")],
        ),
        unittest.mock.patch("subprocess.run", return_value=mock_result),
        unittest.mock.patch(
            "coordinator_core.win_portability.no_console_passthrough_kwargs",
            return_value={"stdout": _sp.PIPE},
        ),
        unittest.mock.patch("sys.stdout", captured_out),
    ):
        rc = _invoke()

    assert rc == 0
    assert written_path in captured_out.getvalue(), (
        "success must re-print the piped child stdout so the artifact "
        "path reaches the caller's own captured stdout"
    )


def test_success_relays_nothing_when_stdout_not_piped():
    """Real-fd leg (an interactive terminal): the child already wrote
    straight to the operator's console, so `result.stdout` stays `None`
    and nothing is re-printed — no duplicate line."""
    mock_result = unittest.mock.MagicMock()
    mock_result.returncode = 0
    mock_result.stdout = None

    import _queue_append_locator

    captured_out = io.StringIO()
    with (
        unittest.mock.patch.object(_cli_mod, "_dedup_check", return_value=[]),
        unittest.mock.patch.object(
            _queue_append_locator, "find_cli_cmd",
            return_value=["python3", str(_BIN_DIR / "coordinator-queue-append.py")],
        ),
        unittest.mock.patch("subprocess.run", return_value=mock_result),
        unittest.mock.patch(
            "coordinator_core.win_portability.no_console_passthrough_kwargs",
            return_value={"stdout": 1, "stderr": 2},
        ),
        unittest.mock.patch("sys.stdout", captured_out),
    ):
        rc = _invoke()

    assert rc == 0
    assert captured_out.getvalue() == ""


# ---------------------------------------------------------------------------
# Swept-tmp-root refusal propagation (2026-09-18)
#
# Bug: state/bug-backlog/2026-09-18-coordinator-queue-append-writes-into-a-swept-tmp-root.yaml
# `coordinator-lesson-add --scope project` exited 0, printed nothing, and
# wrote no file when the delegated `coordinator-queue-append` call hit the
# swept-tmp-root defect and returned a plausible-looking write that had
# actually landed in a directory pytest had already swept. Once queue-append
# was fixed to refuse loudly (nonzero exit, one stderr line) for that shape,
# this wrapper's own `result.returncode != 0` relay (exercised above by the
# no-fd-leg tests) must carry that refusal through unchanged. This section
# pins the refusal's own message specifically, plus this CLI's OWN local
# swept-root gate in `_isolation_root` (the dedup pre-check must refuse
# before ever spawning the child, not silently no-op the dedup scan).
# ---------------------------------------------------------------------------

_SWEPT_ROOT_REFUSAL = (
    b"error: coordinator-queue-append: refusing to write under "
    b"QUEUE_APPEND_OUTPUT_ROOT='/tmp/already-gone' \xe2\x80\x94 this "
    b"test-isolation root resolves under the system temp directory and no "
    b"longer exists.\n"
)


def test_swept_root_child_refusal_is_relayed_not_swallowed():
    """The queue-append refusal for a swept QUEUE_APPEND_OUTPUT_ROOT must
    reach the operator through this wrapper, exit code and message both —
    never a silent exit 0."""
    rc, emitted, mock_run = _run_with_stdio({}, _SWEPT_ROOT_REFUSAL, 1)

    assert rc == 1
    assert "coordinator-queue-append exited 1" in emitted
    assert "resolves under the system temp directory" in emitted, (
        "the child's refusal text is the whole point of the relay"
    )


def test_swept_isolation_root_refuses_before_spawning_child():
    """`_isolation_root`'s OWN swept-root gate (the dedup pre-check's
    QUEUE_APPEND_OUTPUT_ROOT read) must refuse loudly and never reach
    `subprocess.run` at all — a silent dedup no-op here previously masked a
    write that then landed nowhere."""
    import tempfile

    swept_root = os.path.join(tempfile.gettempdir(), "coordinator-lesson-add-swept-root-gone")
    if os.path.isdir(swept_root):
        os.rmdir(swept_root)
    assert not os.path.isdir(swept_root)

    captured = io.StringIO()
    with (
        unittest.mock.patch.dict(
            os.environ,
            {
                "PYTEST_CURRENT_TEST": "swept-root-test",
                _cli_mod._QUEUE_APPEND_OUTPUT_ROOT_ENV: swept_root,
            },
        ),
        unittest.mock.patch("sys.stderr", captured),
    ):
        try:
            _cli_mod._isolation_root(
                _cli_mod._QUEUE_APPEND_OUTPUT_ROOT_ENV, "coordinator-lesson-add"
            )
            raised = False
        except SystemExit as exc:
            raised = True
            assert exc.code != 0

    assert raised, "a swept isolation root must refuse (SystemExit), not return a value"
    assert "resolves under the system temp directory" in captured.getvalue()


def test_is_swept_tmp_root_predicate():
    # Paths are built under tempfile.gettempdir() itself: the suite redirects
    # the temp dir away from pytest's tmp_path tree, so tmp_path is not "under
    # the system temp directory" as the predicate defines it.
    import shutil
    import tempfile

    live = tempfile.mkdtemp(prefix="lesson-add-live-")
    try:
        swept = os.path.join(tempfile.gettempdir(), "lesson-add-already-gone")
        assert _cli_mod._is_swept_tmp_root(swept) is True
        assert _cli_mod._is_swept_tmp_root(live) is False
        assert _cli_mod._is_swept_tmp_root("/no/such/repo/state/lessons") is False
    finally:
        shutil.rmtree(live, ignore_errors=True)
