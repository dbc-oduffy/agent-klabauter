"""
test_cross_repo_memo_draft.py — tests for the draft lifecycle subcommands (C1).

Spec backlink: docs/plans/2026-06-15-cross-repo-memo-draft-lifecycle.md § C1

Purpose: Verify the draft/list/discard/compose verbs and subcommand scaffolding:
C1 tests:
  - Test 1: draft creates .coordinator-local/memo-outbox/<topic>.md with valid frontmatter
  - Test 2: draft on existing topic exits 2 with collision hint (AC11)

The former C2 send-lifecycle tests (Test 3-7: send consumes outbox, missing
topic, malformed outbox, receiver unresolvable, engine refusal, already-sent,
supersedes) were removed 2026-08-23 along with the `send` verb/memo.send op
itself (PM ruling: a killed op dies outright, no stub) — nothing in this
file exercises `send`/`_cmd_send`/`_send_via_engine` any more.

Fixture shape mirrors test_cross_repo_memo.py:
  - CLAUDE_HOME env var for isolation
  - MACHINE_LOCAL_IMPL env var for mock machine-local
  - _run_dispatcher / _load_dispatcher_module helpers (verbatim from sibling)
  - _parse_frontmatter helper (verbatim from sibling)

Real-op seam plumbing (2026-07-21 trampoline flip, harness repair): draft/list
dispatch through cc_invoke.route_mutation onto the engine repo's memo.draft/
memo.list_outbox ops — there is no local direct-write fallback. Tests
exercising these verbs need a fixture-resolvable engine root (via
`_resolve_test_agent_klabauter_root`, the same cc_invoke four-rung ladder
test_cross_repo_memo.py's helper of the same name uses) and, for draft (whose
engine op classifies/resolves the `to` receiver directly against
`<COORDINATOR_SETTINGS_HOME>/machine-local/registry.toml` via stdlib tomllib
— a DISTINCT surface from the MACHINE_LOCAL_IMPL stub, which only satisfies
this CLI's OWN pre-checks), an isolated registry.toml written via
`_write_registry_toml` under a `COORDINATOR_SETTINGS_HOME` env var pointed at the
same claude_home tmpdir tests already use for MACHINE_LOCAL_IMPL isolation.
engine-root-unresolvable machines SKIP (never silently degrade) via `skip_test`.

Run with: python3 -m pytest coordinator/bin/test_cross_repo_memo_draft.py
"""

from __future__ import annotations

import datetime
import os
import subprocess
import sys
import tempfile
import textwrap

import pytest
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


TESTS_SKIPPED = 0
SKIPS: list[str] = []


def _script_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "cross-repo-memo.py")


def _sibling_content_root_probe() -> str:
    """Env-independent fallback: locate the sibling coordinator-content-repo checkout by
    walking up from THIS file to the engine repo root, then probing that
    root's own parent directory for the fleet's conventional sibling-clone
    name, `coordinator-content-repo` (see project CLAUDE.md "sibling coordinator-content-repo
    checkout"). Not a hand-typed absolute path -- portable to any machine
    that clones the fleet repos side-by-side.

    Exists because `coordinator_core.testing.content_root.resolve_content_root()`
    is itself CLAUDE_HOME/COORDINATOR_SETTINGS_HOME-anchored (registry +
    content-root pointer rungs) -- on a machine where those env vars are
    pinned to an isolated tmpdir (every test in this file does this, and a
    fully-isolated-home CI/reproducer run does it for the WHOLE process),
    that resolver returns "" even though the sibling checkout is sitting
    right there on disk. This probe never touches CLAUDE_HOME/
    COORDINATOR_SETTINGS_HOME at all.

    Returns "" if no candidate carries the manifest.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    agent_klabauter_root = here
    for _ in range(8):
        if os.path.isdir(os.path.join(agent_klabauter_root, ".git")):
            break
        parent = os.path.dirname(agent_klabauter_root)
        if parent == agent_klabauter_root:
            return ""
        agent_klabauter_root = parent
    else:
        return ""
    candidate = os.path.join(os.path.dirname(agent_klabauter_root), "coordinator-content-repo")
    manifest = os.path.join(
        candidate, "coordinator", "schemas", "coordinator-registry.manifest.json"
    )
    return candidate if os.path.isfile(manifest) else ""


def _resolve_content_root_for_tests() -> str:
    """Best-effort coordinator-content-repo sibling root, forwarded as REPO_CONTENT_ROOT to every
    spawned CLI invocation in this file, AND pinned into this process's own
    `os.environ` (see below `_CONTENT_ROOT_FOR_TESTS` bootstrap) so any in-process
    import of `coordinator_registry` resolves too.

    coordinator/bin/lib/coordinator_registry.py's manifest ladder falls back
    to a machine-local `repos.content_root` lookup that is itself CLAUDE_HOME/
    COORDINATOR_SETTINGS_HOME-anchored -- every test in this file points those
    at an isolated tmpdir for fixture isolation, which collaterally starves
    that fallback too. Resolving it once here and forwarding it as an
    explicit REPO_CONTENT_ROOT override (coordinator_registry.py's own rung-1b override)
    keeps the manifest read working without touching what each test actually
    asserts on. Mirrors coordinator/bin/test_coordinator_queue_append.py's
    helper of the same name.

    Negative-spec: `resolve_content_root()` alone is NOT sufficient here -- it
    reads CLAUDE_HOME/COORDINATOR_SETTINGS_HOME internally, so it goes empty
    under a whole-process isolated-home run even though the sibling checkout
    is present on disk; `_sibling_content_root_probe()` is the env-independent
    fallback that keeps this file hermetic to ambient machine state.
    """
    try:
        from coordinator_core.testing.content_root import resolve_content_root

        root = resolve_content_root()
    except Exception:
        root = ""
    if root and os.path.isdir(root):
        return root
    return _sibling_content_root_probe()


_CONTENT_ROOT_FOR_TESTS = _resolve_content_root_for_tests()
# Pinned into THIS process's environ (not just forwarded per-subprocess) so
# any in-process import of `coordinator_registry` sees the same override
# coordinator_registry.py's own rung-1b (`REPO_CONTENT_ROOT` env) already honors,
# rather than raising FileNotFoundError before any subprocess is even
# spawned. `setdefault` respects an operator's own pre-set REPO_CONTENT_ROOT.
if _CONTENT_ROOT_FOR_TESTS:
    os.environ.setdefault("REPO_CONTENT_ROOT", _CONTENT_ROOT_FOR_TESTS)


def _load_dispatcher_module():
    import importlib.util
    from importlib.machinery import SourceFileLoader

    loader = SourceFileLoader("cross_repo_memo", _script_path())
    spec = importlib.util.spec_from_loader("cross_repo_memo", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _python() -> str:
    return sys.executable


def _with_content_root(env: dict[str, str]) -> dict[str, str]:
    """Forward REPO_CONTENT_ROOT into a test env dict unless the caller already set it."""
    if "REPO_CONTENT_ROOT" not in env and _CONTENT_ROOT_FOR_TESTS:
        env = {**env, "REPO_CONTENT_ROOT": _CONTENT_ROOT_FOR_TESTS}
    # The isolated registry reads as a consumer box, where memos default off.
    return {"MACHINE_LOCAL_COORDINATOR_FEATURE_CROSS_REPO_MEMOS": "on", **env}


def _run_dispatcher(args: list[str], env: dict[str, str], stdin_text: str = "") -> subprocess.CompletedProcess:
    return subprocess.run(
        [_python(), _script_path()] + args,
        env={**os.environ, **_with_content_root(env)},
        capture_output=True,
        text=True,
        input=stdin_text,
    )


def _parse_frontmatter(content: str) -> dict[str, str]:
    lines = content.splitlines()
    in_fm = False
    fm: dict[str, str] = {}
    for line in lines:
        if line.strip() == "---":
            if not in_fm:
                in_fm = True
                continue
            else:
                break
        if in_fm and ":" in line:
            key, _, rest = line.partition(":")
            v = rest.strip()
            if v.startswith('"'):
                raw_rest = line[len(key) + 1:].strip()
                if raw_rest.startswith('"'):
                    i = 1
                    chars = []
                    while i < len(raw_rest):
                        c = raw_rest[i]
                        if c == '\\' and i + 1 < len(raw_rest):
                            nc = raw_rest[i + 1]
                            if nc == '"':
                                chars.append('"')
                            elif nc == '\\':
                                chars.append('\\')
                            elif nc == 'n':
                                chars.append('\n')
                            elif nc == 'r':
                                chars.append('\r')
                            elif nc == 't':
                                chars.append('\t')
                            else:
                                chars.append(nc)
                            i += 2
                            continue
                        if c == '"':
                            break
                        chars.append(c)
                        i += 1
                    v = ''.join(chars)
                else:
                    v = v.replace('\\"', '"').replace("\\\\", "\\")
            fm[key.strip()] = v
    return fm


def skip_test(name: str, reason: str) -> None:
    global TESTS_SKIPPED
    TESTS_SKIPPED += 1
    msg = f"  SKIP: {name} — {reason}"
    SKIPS.append(msg)
    print(msg)


def _resolve_test_agent_klabauter_root() -> str | None:
    lib_dir = os.path.join(os.path.dirname(_script_path()), "lib")
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    import cc_invoke  # noqa: E402 (late import after sys.path manipulation)
    try:
        return cc_invoke._resolve_agent_klabauter_root()
    except RuntimeError:
        return None


def _write_registry_toml(settings_home: str, entries: dict[str, str]) -> None:
    """Write an ISOLATED machine-local registry.toml under settings_home mapping
    each repos.<key> -> path — the exact surface agent-klabauter's memo.draft/memo.send
    ops read directly via stdlib tomllib (COORDINATOR_SETTINGS_HOME/machine-local/
    registry.toml). Distinct from MACHINE_LOCAL_IMPL, which only affects this
    CLI's OWN (DoE-side) machine-local lookups (sender-identity WARNING,
    publish-target mirror enumeration, etc.) — the engine-side classify_receiver/
    resolve_receiver_inbox resolution this fixture needs to satisfy reads this
    file directly, bypassing MACHINE_LOCAL_IMPL entirely.
    """
    import json as _json
    reg_dir = os.path.join(settings_home, "machine-local")
    os.makedirs(reg_dir, exist_ok=True)
    for path in entries.values():
        os.makedirs(os.path.join(path, ".git"), exist_ok=True)
    with open(os.path.join(reg_dir, "registry.toml"), "w", encoding="utf-8") as f:
        for key, path in entries.items():
            f.write(f'"{key}" = {_json.dumps(path)}\n')


def _repo_key_for(to: str) -> str:
    """Mirror memo_send.py's convention_repo_key (strip trailing '-em', dashes->
    underscores, prefix 'repos.') for the isolated registry.toml a real-op test
    writes — the engine resolves `to` against this exact convention when no
    content-root manifest/alias is present in the isolated fixture (there is
    none — CLAUDE_HOME points at an isolated tmpdir with no sentinel)."""
    suffix = to[:-3] if to.endswith("-em") else to
    return "repos." + suffix.replace("-", "_")


def _make_mock_machine_local(tmpdir: str, return_value: str | None) -> str:
    stub_path = os.path.join(tmpdir, "_mock_machine_local.py")
    if return_value is None:
        script = textwrap.dedent("""\
            #!/usr/bin/env python3
            import sys
            print("machine-local: key not found", file=sys.stderr)
            sys.exit(1)
        """)
    else:
        escaped = return_value.replace("\\", "\\\\")
        script = textwrap.dedent(f"""\
            #!/usr/bin/env python3
            import sys
            print("{escaped}")
            sys.exit(0)
        """)
    with open(stub_path, "w", encoding="utf-8") as f:
        f.write(script)
    return stub_path


def _make_git_repo(parent_dir: str, name: str = "sender_repo") -> str:
    repo_dir = os.path.join(parent_dir, name)
    os.makedirs(repo_dir)
    git_setup.run(["git", "init", repo_dir], capture_output=True, check=False)
    git_setup.run(
        ["git", "-C", repo_dir, "config", "user.email", "test@test.com"],
        capture_output=True, check=False,
    )
    git_setup.run(
        ["git", "-C", repo_dir, "config", "user.name", "Test"],
        capture_output=True, check=False,
    )
    return repo_dir


def _run_dispatcher_in_repo(
    repo_dir: str,
    args: list[str],
    env: dict[str, str],
    stdin_text: str = "",
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [_python(), _script_path()] + args,
        env={**os.environ, **_with_content_root(env)},
        capture_output=True,
        text=True,
        input=stdin_text,
        cwd=repo_dir,
    )


def test_draft_creates_outbox_file() -> None:
    name = "test_draft_creates_outbox_file"

    agent_klabauter_root = _resolve_test_agent_klabauter_root()
    if agent_klabauter_root is None:
        skip_test(name, "the engine root is unresolvable on this machine — cannot exercise the real memo.draft op")
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        claude_home = os.path.join(tmpdir, "claude_home")
        os.makedirs(claude_home, exist_ok=True)

        mock_impl = _make_mock_machine_local(tmpdir, None)
        _write_registry_toml(claude_home, {_repo_key_for("claude-central-em"): claude_home, _repo_key_for("sender_repo-em"): sender_repo})

        env = {
            "MACHINE_LOCAL_IMPL": mock_impl,
            "CLAUDE_HOME": claude_home,
            "COORDINATOR_SETTINGS_HOME": claude_home,
            "COORDINATOR_ENGINE_ROOT": agent_klabauter_root,
        }

        result = _run_dispatcher_in_repo(
            sender_repo,
            [
                "draft", "test-c1-draft", "--kind", "fyi",
                "--to", "claude-central-em",
                "--title", "C1 draft test memo",
                "--summary", "A test summary for the draft command",
            ],
            env=env,
        )

        if result.returncode != 0:
            raise AssertionError(f"{name}: " + (f"draft exited {result.returncode}: stdout={result.stdout!r} stderr={result.stderr!r}"))

        outbox_path = os.path.join(sender_repo, ".coordinator-local", "memo-outbox", "test-c1-draft.md")
        if not os.path.isfile(outbox_path):
            raise AssertionError(f"{name}: " + (f"outbox file not found at {outbox_path}. stdout: {result.stdout!r}"))

        with open(outbox_path, encoding="utf-8") as f:
            content = f.read()

        fm = _parse_frontmatter(content)

        if fm.get("status") != "draft":
            raise AssertionError(f"{name}: " + (f"status should be 'draft', got: {fm.get('status')!r}. frontmatter fields: {fm}"))
        if not fm.get("to"):
            raise AssertionError(f"{name}: " + (f"'to' field missing from frontmatter. fields: {fm}"))
        if fm.get("to") != "claude-central-em":
            raise AssertionError(f"{name}: " + (f"'to' should be 'claude-central-em', got: {fm.get('to')!r}"))
        if fm.get("title") != "C1 draft test memo":
            raise AssertionError(f"{name}: " + (f"'title' should be 'C1 draft test memo', got: {fm.get('title')!r}"))
        if not fm.get("from"):
            raise AssertionError(f"{name}: " + (f"'from' field missing (sender identity). fields: {fm}"))
        if not fm.get("summary"):
            raise AssertionError(f"{name}: " + (f"'summary' field missing. fields: {fm}"))

        # Assert body placeholder present. Wording now comes from agent-klabauter's
        # memo_draft.py _BODY_PLACEHOLDER (engine now owns draft composition,
        # 2026-07-21 A8 cutover) — "deliver it via memo.send" replaces the old
        # CLI-local "cross-repo-memo send" literal; check for the durable
        # substance (a placeholder comment referencing memo.compose/memo.send),
        # not either implementation's exact wording.
        if "memo.compose" not in content or "memo.send" not in content:
            raise AssertionError(f"{name}: " + (f"body placeholder missing from outbox file. content: {content!r}"))

        if not result.stdout.strip():
            raise AssertionError(f"{name}: " + ("stdout should contain the outbox path, got empty stdout"))
        stdout_path = result.stdout.strip()
        if not os.path.isabs(stdout_path):
            raise AssertionError(f"{name}: " + (f"stdout should contain absolute path, got: {stdout_path!r}"))


def test_draft_collision_exits_2() -> None:
    name = "test_draft_collision_exits_2"

    agent_klabauter_root = _resolve_test_agent_klabauter_root()
    if agent_klabauter_root is None:
        skip_test(name, "the engine root is unresolvable on this machine — cannot exercise the real memo.draft op")
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        claude_home = os.path.join(tmpdir, "claude_home")
        os.makedirs(claude_home, exist_ok=True)

        mock_impl = _make_mock_machine_local(tmpdir, None)
        _write_registry_toml(claude_home, {_repo_key_for("claude-central-em"): claude_home, _repo_key_for("sender_repo-em"): sender_repo})
        env = {
            "MACHINE_LOCAL_IMPL": mock_impl,
            "CLAUDE_HOME": claude_home,
            "COORDINATOR_SETTINGS_HOME": claude_home,
            "COORDINATOR_ENGINE_ROOT": agent_klabauter_root,
        }

        result1 = _run_dispatcher_in_repo(
            sender_repo,
            [
                "draft", "collision-topic", "--kind", "fyi",
                "--to", "claude-central-em",
                "--title", "Original memo title",
            ],
            env=env,
        )
        if result1.returncode != 0:
            raise AssertionError(f"{name}: " + (f"first draft failed: exit {result1.returncode}, stderr: {result1.stderr!r}"))

        outbox_path = os.path.join(sender_repo, ".coordinator-local", "memo-outbox", "collision-topic.md")
        if not os.path.isfile(outbox_path):
            raise AssertionError(f"{name}: " + (f"outbox file not found after first draft: {outbox_path}"))

        with open(outbox_path, encoding="utf-8") as f:
            original_content = f.read()

        result2 = _run_dispatcher_in_repo(
            sender_repo,
            [
                "draft", "collision-topic", "--kind", "fyi",
                "--to", "claude-central-em",
                "--title", "Different title — should not overwrite",
            ],
            env=env,
        )

        if result2.returncode != 2:
            raise AssertionError(f"{name}: " + (f"second draft should exit 2 (collision), got: {result2.returncode}. stderr: {result2.stderr!r}"))

        combined = result2.stdout + result2.stderr
        if "compose" not in combined.lower():
            raise AssertionError(f"{name}: " + (f"collision hint should mention 'compose'. output: {combined!r}"))
        if "discard" not in combined.lower():
            raise AssertionError(f"{name}: " + (f"collision hint should mention 'discard'. output: {combined!r}"))

        with open(outbox_path, encoding="utf-8") as f:
            after_content = f.read()
        if after_content != original_content:
            raise AssertionError(f"{name}: " + ("original outbox file was modified by the colliding draft call"))


def _make_mock_machine_local_keys_and_get(tmpdir: str, key_paths: dict) -> str:
    stub_path = os.path.join(tmpdir, "_mock_ml_keys_get.py")
    kp_repr = repr(key_paths)
    script = textwrap.dedent(f"""\
        #!/usr/bin/env python3
        import sys
        kp = {kp_repr}
        argv = sys.argv[1:]
        if argv and argv[0] == "keys":
            for k in kp:
                print(k)
            sys.exit(0)
        if len(argv) == 2 and argv[0] == "get" and kp.get(argv[1]) is not None:
            print(kp[argv[1]])
            sys.exit(0)
        print("machine-local: key not found", file=sys.stderr)
        sys.exit(1)
    """)
    with open(stub_path, "w", encoding="utf-8") as f:
        f.write(script)
    return stub_path


# test_draft_unknown_receiver_rejected (asserted exit 2) and
# test_draft_publish_target_receiver_rejected (asserted exit 1 + owner-named
# rejection) DELETED 2026-07-21 (A8 strangler cutover, verb #5 `draft`) — both
# asserted the retired publish-target(1)/unknown-receiver(2)/registry-error(3)
# exit-code split. memo.draft's engine-side classify_receiver now coarsens ALL
# classify/setup rejections into a single exit_code:1 setup-error envelope
# whose reason string is logged daemon-side only (not on the wire) — the 1/2/3
# split is unreconstructable by design (PM-accepted tradeoff; see _cmd_draft's
# own "ACCEPTED BEHAVIOR CHANGE" docstring in coordinator/bin/cross-repo-memo.py).
#
# test_draft_unresolved_receiver_warns_but_creates DELETED 2026-07-21 (same
# cutover, additional finding beyond the dispatch brief's named list) — it
# asserted the OLD DoE-local `_classify_receiver`'s "registered-but-unresolved
# key -> WARNING, draft still created" fallthrough. That function was DELETED
# 2026-07-21 (see coordinator/bin/cross-repo-memo.py:966 "_classify_receiver
# (draft-time receiver classification) DELETED"); its sole caller now passes
# classify_receiver:True to agent-klabauter's memo.draft, whose engine-side
# _classify_receiver_for_draft has NO analogous "warn but proceed" branch — a
# `to` that fails resolve_receiver_inbox (present-with-empty-value or fully
# absent registry key; read_registry_repos() treats both identically per its
# own docstring: "an empty string means declared but unset — not a hit") is
# unconditionally UNKNOWN RECEIVER, hard-refused exit 1. Confirmed via direct
# probe against the real memo.draft op (declared-empty repos.dronesim key):
# exit 1, "route_mutation: op='memo.draft' refused", not exit 0 + WARNING.


def test_draft_resolved_sibling_receiver_ok() -> None:
    name = "test_draft_resolved_sibling_receiver_ok"

    agent_klabauter_root = _resolve_test_agent_klabauter_root()
    if agent_klabauter_root is None:
        skip_test(name, "the engine root is unresolvable on this machine — cannot exercise the real memo.draft op")
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        claude_home = os.path.join(tmpdir, "claude_home")
        os.makedirs(claude_home, exist_ok=True)
        receiver_repo = os.path.join(tmpdir, "receiver_repo")
        os.makedirs(receiver_repo, exist_ok=True)

        mock_impl = _make_mock_machine_local_keys_and_get(
            tmpdir, {"repos.project_rag": receiver_repo}
        )
        _write_registry_toml(claude_home, {_repo_key_for("example-retrieval-repo-em"): receiver_repo, _repo_key_for("sender_repo-em"): sender_repo})
        env = {
            "MACHINE_LOCAL_IMPL": mock_impl,
            "CLAUDE_HOME": claude_home,
            "COORDINATOR_SETTINGS_HOME": claude_home,
            "COORDINATOR_ENGINE_ROOT": agent_klabauter_root,
        }

        result = _run_dispatcher_in_repo(
            sender_repo,
            ["draft", "sibling-recv", "--to", "example-retrieval-repo-em", "--title", "x", "--kind", "fyi"],
            env=env,
        )

        if result.returncode != 0:
            raise AssertionError(f"{name}: " + (f"resolved sibling receiver should exit 0, got {result.returncode}. stderr: {result.stderr!r}"))

        outbox_path = os.path.join(sender_repo, ".coordinator-local", "memo-outbox", "sibling-recv.md")
        if not os.path.isfile(outbox_path):
            raise AssertionError(f"{name}: " + (f"resolved sibling receiver should create the draft: {outbox_path}"))


def test_draft_premise_check_advisory_fires_and_does_not_crash() -> None:
    """A premise-bearing kind against a LOCAL receiver prints the advisory and exits 0.

    Regression pin. `_print_premise_check_advisory` read a module constant
    (`_PREMISE_BEARING_KINDS`) that was never defined, so every invocation
    reaching that line died on NameError -- AFTER the draft file had already
    been written. The operation succeeded and reported as a traceback, which is
    the worst available shape: a caller under the report-don't-hand-author rule
    reads it as "the CLI is unavailable", and the one thing that follows is
    someone hand-writing into the sibling's tree -- exactly what this CLI exists
    to prevent (CLAUDE.md, never hand-write a cross-repo memo).

    Two assertions, because either alone would have stayed green through the
    bug: exit 0 (the crash) AND the advisory text on stderr (the dead feature).
    The advisory only fires for `ask`/`proposal` against a resolved local
    receiver, per `_print_premise_check_advisory`'s docstring, so this test
    supplies both conditions.
    """
    name = "test_draft_premise_check_advisory_fires_and_does_not_crash"

    agent_klabauter_root = _resolve_test_agent_klabauter_root()
    if agent_klabauter_root is None:
        skip_test(name, "the engine root is unresolvable on this machine — cannot exercise the real memo.draft op")
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        claude_home = os.path.join(tmpdir, "claude_home")
        os.makedirs(claude_home, exist_ok=True)
        receiver_repo = os.path.join(tmpdir, "receiver_repo")
        os.makedirs(receiver_repo, exist_ok=True)

        mock_impl = _make_mock_machine_local_keys_and_get(
            tmpdir, {"repos.project_rag": receiver_repo}
        )
        _write_registry_toml(claude_home, {_repo_key_for("example-retrieval-repo-em"): receiver_repo, _repo_key_for("sender_repo-em"): sender_repo})
        env = {
            "MACHINE_LOCAL_IMPL": mock_impl,
            "CLAUDE_HOME": claude_home,
            "COORDINATOR_SETTINGS_HOME": claude_home,
            "COORDINATOR_ENGINE_ROOT": agent_klabauter_root,
        }

        result = _run_dispatcher_in_repo(
            sender_repo,
            ["draft", "premise-pin", "--to", "example-retrieval-repo-em", "--title", "x", "--kind", "ask"],
            env=env,
        )

        if result.returncode != 0:
            raise AssertionError(
                f"{name}: premise-bearing draft should exit 0, got {result.returncode}. "
                f"stderr: {result.stderr!r}"
            )

        if "Premise check (ask)" not in (result.stderr or ""):
            raise AssertionError(
                f"{name}: the premise-check advisory should fire for kind=ask against a "
                f"resolved local receiver, but stderr carried none of it: {result.stderr!r}"
            )

        outbox_path = os.path.join(sender_repo, ".coordinator-local", "memo-outbox", "premise-pin.md")
        if not os.path.isfile(outbox_path):
            raise AssertionError(f"{name}: the draft should still be written: {outbox_path}")


def _make_outbox_file(sender_repo: str, topic: str, content: str) -> str:
    outbox_dir = os.path.join(sender_repo, ".coordinator-local", "memo-outbox")
    os.makedirs(outbox_dir, exist_ok=True)
    path = os.path.join(outbox_dir, f"{topic}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def _backdate_file(path: str, seconds_ago: float) -> None:
    import time
    now = time.time()
    past = now - seconds_ago
    os.utime(path, (past, past))


def test_list_enumerates_with_age() -> None:
    name = "test_list_enumerates_with_age"

    agent_klabauter_root = _resolve_test_agent_klabauter_root()
    if agent_klabauter_root is None:
        skip_test(name, "the engine root is unresolvable on this machine — cannot exercise the real memo.list_outbox op")
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        claude_home = os.path.join(tmpdir, "claude_home")
        os.makedirs(claude_home, exist_ok=True)

        mock_impl = _make_mock_machine_local(tmpdir, None)
        env = {
            "MACHINE_LOCAL_IMPL": mock_impl,
            "CLAUDE_HOME": claude_home,
            "COORDINATOR_ENGINE_ROOT": agent_klabauter_root,
        }

        today = datetime.date.today().isoformat()

        fresh_topic = "fresh-draft"
        stale_topic = "stale-draft"

        fresh_content = textwrap.dedent(f"""\
            ---
            title: "Fresh draft"
            from: "test-sender-em"
            to: "claude-central-em"
            created: "{today}"
            status: draft
            delivery_mode: receiver-repo
            summary: "A fresh draft"
            ---

            Fresh body.
        """)
        stale_content = textwrap.dedent(f"""\
            ---
            title: "Stale draft"
            from: "test-sender-em"
            to: "claude-central-em"
            created: "{today}"
            status: draft
            delivery_mode: receiver-repo
            summary: "A stale draft"
            ---

            Stale body.
        """)

        fresh_path = _make_outbox_file(sender_repo, fresh_topic, fresh_content)
        stale_path = _make_outbox_file(sender_repo, stale_topic, stale_content)

        _backdate_file(stale_path, 25 * 3600)

        result = _run_dispatcher_in_repo(
            sender_repo,
            ["list"],
            env=env,
        )

        if result.returncode != 0:
            raise AssertionError(f"{name}: " + (f"list exited {result.returncode}: stdout={result.stdout!r} stderr={result.stderr!r}"))

        output = result.stdout
        if fresh_topic not in output:
            raise AssertionError(f"{name}: " + (f"fresh topic '{fresh_topic}' not in list output: {output!r}"))
        if stale_topic not in output:
            raise AssertionError(f"{name}: " + (f"stale topic '{stale_topic}' not in list output: {output!r}"))

        lines = [l for l in output.splitlines() if l.strip()]
        stale_line = next((l for l in lines if stale_topic in l), None)
        fresh_line = next((l for l in lines if fresh_topic in l), None)

        if stale_line is None:
            raise AssertionError(f"{name}: " + (f"no output line found for stale topic. output: {output!r}"))
        if fresh_line is None:
            raise AssertionError(f"{name}: " + (f"no output line found for fresh topic. output: {output!r}"))
        if "[stale]" not in stale_line:
            raise AssertionError(f"{name}: " + (f"stale topic line should contain '[stale]'. line: {stale_line!r}"))
        if "[stale]" in fresh_line:
            raise AssertionError(f"{name}: " + (f"fresh topic line should NOT contain '[stale]'. line: {fresh_line!r}"))


def test_list_empty_prints_no_drafts() -> None:
    name = "test_list_empty_prints_no_drafts"

    agent_klabauter_root = _resolve_test_agent_klabauter_root()
    if agent_klabauter_root is None:
        skip_test(name, "the engine root is unresolvable on this machine — cannot exercise the real memo.list_outbox op")
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        claude_home = os.path.join(tmpdir, "claude_home")
        os.makedirs(claude_home, exist_ok=True)

        mock_impl = _make_mock_machine_local(tmpdir, None)
        env = {
            "MACHINE_LOCAL_IMPL": mock_impl,
            "CLAUDE_HOME": claude_home,
            "COORDINATOR_ENGINE_ROOT": agent_klabauter_root,
        }


        result = _run_dispatcher_in_repo(
            sender_repo,
            ["list"],
            env=env,
        )

        if result.returncode != 0:
            raise AssertionError(f"{name}: " + (f"list empty should exit 0, got {result.returncode}: stderr={result.stderr!r}"))

        combined = result.stdout + result.stderr
        if "no drafts" not in combined.lower():
            raise AssertionError(f"{name}: " + (f"list empty should output 'no drafts'. output: {combined!r}"))


def test_discard_removes_file() -> None:
    name = "test_discard_removes_file"

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        claude_home = os.path.join(tmpdir, "claude_home")
        os.makedirs(claude_home, exist_ok=True)

        mock_impl = _make_mock_machine_local(tmpdir, None)
        env = {
            "MACHINE_LOCAL_IMPL": mock_impl,
            "CLAUDE_HOME": claude_home,
        }

        today = datetime.date.today().isoformat()
        topic = "discard-me"
        content = textwrap.dedent(f"""\
            ---
            title: "To be discarded"
            from: "test-sender-em"
            to: "claude-central-em"
            created: "{today}"
            status: draft
            delivery_mode: receiver-repo
            summary: "Will be discarded"
            ---

            Body.
        """)
        outbox_path = _make_outbox_file(sender_repo, topic, content)

        if not os.path.isfile(outbox_path):
            raise AssertionError(f"{name}: " + (f"Test setup failed — file not written: {outbox_path}"))

        result = _run_dispatcher_in_repo(
            sender_repo,
            ["discard", topic],
            env=env,
        )

        if result.returncode != 0:
            raise AssertionError(f"{name}: " + (f"discard exited {result.returncode}: stdout={result.stdout!r} stderr={result.stderr!r}"))

        if os.path.isfile(outbox_path):
            raise AssertionError(f"{name}: " + (f"outbox file should be removed after discard, still exists: {outbox_path}"))


def test_discard_missing_topic() -> None:
    name = "test_discard_missing_topic"

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        claude_home = os.path.join(tmpdir, "claude_home")
        os.makedirs(claude_home, exist_ok=True)

        mock_impl = _make_mock_machine_local(tmpdir, None)
        env = {
            "MACHINE_LOCAL_IMPL": mock_impl,
            "CLAUDE_HOME": claude_home,
        }

        result = _run_dispatcher_in_repo(
            sender_repo,
            ["discard", "no-such-topic-xyz"],
            env=env,
        )

        if result.returncode == 0:
            raise AssertionError(f"{name}: " + (f"discard of missing topic should exit non-zero, got 0. stdout: {result.stdout!r}"))

        combined = result.stdout + result.stderr
        if "list" not in combined.lower():
            raise AssertionError(f"{name}: " + (f"missing-topic discard should hint about 'list'. output: {combined!r}"))


def test_compose_prints_path_default() -> None:
    """compose <topic> prints the absolute outbox path; exits 0. No editor exec.

    The test runner does NOT have $EDITOR set (or it is cleared in env).
    Asserts: stdout is an absolute path, exit 0.
    CRITICAL: this test verifies the safe default — compose never execs an editor
    unconditionally (the F12 footgun the plan exists to prevent).
    """
    name = "test_compose_prints_path_default"

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        claude_home = os.path.join(tmpdir, "claude_home")
        os.makedirs(claude_home, exist_ok=True)

        mock_impl = _make_mock_machine_local(tmpdir, None)
        env = {
            "MACHINE_LOCAL_IMPL": mock_impl,
            "CLAUDE_HOME": claude_home,
        }
        env_with_no_editor = {**os.environ, **_with_content_root(env)}
        env_with_no_editor.pop("EDITOR", None)

        today = datetime.date.today().isoformat()
        topic = "compose-me"
        content = textwrap.dedent(f"""\
            ---
            title: "Composable draft"
            from: "test-sender-em"
            to: "claude-central-em"
            created: "{today}"
            status: draft
            delivery_mode: receiver-repo
            summary: "Will be composed"
            ---

            Body.
        """)
        _make_outbox_file(sender_repo, topic, content)

        result = subprocess.run(
            [_python(), _script_path(), "compose", topic],
            env=env_with_no_editor,
            capture_output=True,
            text=True,
            cwd=sender_repo,
        )

        if result.returncode != 0:
            raise AssertionError(f"{name}: " + (f"compose exited {result.returncode}: stdout={result.stdout!r} stderr={result.stderr!r}"))

        stdout_path = result.stdout.strip()
        if not stdout_path:
            raise AssertionError(f"{name}: " + ("compose should print the outbox path to stdout, got empty"))

        if not os.path.isabs(stdout_path):
            raise AssertionError(f"{name}: " + (f"compose should print absolute path, got: {stdout_path!r}"))

        expected_outbox = os.path.join(sender_repo, ".coordinator-local", "memo-outbox", f"{topic}.md")
        if not os.path.samefile(stdout_path, expected_outbox):
            raise AssertionError(f"{name}: " + (f"compose path {stdout_path!r} does not match expected {expected_outbox!r}"))


def test_compose_missing_topic() -> None:
    name = "test_compose_missing_topic"

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        claude_home = os.path.join(tmpdir, "claude_home")
        os.makedirs(claude_home, exist_ok=True)

        mock_impl = _make_mock_machine_local(tmpdir, None)
        env = {
            "MACHINE_LOCAL_IMPL": mock_impl,
            "CLAUDE_HOME": claude_home,
        }

        result = _run_dispatcher_in_repo(
            sender_repo,
            ["compose", "no-such-topic-xyz"],
            env=env,
        )

        if result.returncode == 0:
            raise AssertionError(f"{name}: " + (f"compose of missing topic should exit non-zero, got 0. stdout: {result.stdout!r}"))

        combined = result.stdout + result.stderr
        if "list" not in combined.lower():
            raise AssertionError(f"{name}: " + (f"missing-topic compose should hint about 'list'. output: {combined!r}"))


def test_compose_open_without_editor() -> None:
    name = "test_compose_open_without_editor"

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        claude_home = os.path.join(tmpdir, "claude_home")
        os.makedirs(claude_home, exist_ok=True)

        mock_impl = _make_mock_machine_local(tmpdir, None)

        today = datetime.date.today().isoformat()
        topic = "compose-open-test"
        content = textwrap.dedent(f"""\
            ---
            title: "Open test draft"
            from: "test-sender-em"
            to: "claude-central-em"
            created: "{today}"
            status: draft
            delivery_mode: receiver-repo
            summary: "Open test"
            ---

            Body.
        """)
        _make_outbox_file(sender_repo, topic, content)

        env_with_no_editor = {**os.environ}
        env_with_no_editor["MACHINE_LOCAL_IMPL"] = mock_impl
        env_with_no_editor["CLAUDE_HOME"] = claude_home
        env_with_no_editor["EDITOR"] = ""
        if _CONTENT_ROOT_FOR_TESTS:
            env_with_no_editor["REPO_CONTENT_ROOT"] = _CONTENT_ROOT_FOR_TESTS

        result = subprocess.run(
            [_python(), _script_path(), "compose", topic, "--open"],
            env=env_with_no_editor,
            capture_output=True,
            text=True,
            cwd=sender_repo,
        )

        if result.returncode != 0:
            raise AssertionError(f"{name}: " + (f"compose --open without EDITOR should exit 0, got {result.returncode}: {result.stderr!r}"))

        combined = result.stdout + result.stderr
        expected_outbox = os.path.join(sender_repo, ".coordinator-local", "memo-outbox", f"{topic}.md")
        if topic not in combined:
            raise AssertionError(f"{name}: " + (f"compose --open should include topic in output. output: {combined!r}"))

        if "editor" not in combined.lower() and "$editor" not in combined.lower():
            raise AssertionError(f"{name}: " + (f"compose --open without EDITOR should warn about EDITOR. output: {combined!r}"))


_KNOWN_FOR_FOLD = ["coordinator-content-repo-em", "example-retrieval-repo-em", "example-retrieval-repo-ue-addon-em"]


def test_repo_name_folds_to_canonical_receiver_id() -> None:
    mod = _load_dispatcher_module()
    for spelled in ("coordinator-content-repo", "content_root", "COORDINATOR-CONTENT-REPO", "project-rag"):
        got = mod._canonical_receiver_for(spelled, _KNOWN_FOR_FOLD)
        want = "coordinator-content-repo-em" if spelled.lower().startswith("doe") else "example-retrieval-repo-em"
        assert got == want, f"{spelled!r} -> {got!r}, want {want!r}"


def test_unknown_or_ambiguous_repo_name_is_not_folded() -> None:
    mod = _load_dispatcher_module()
    assert mod._canonical_receiver_for("project", _KNOWN_FOR_FOLD) is None
    assert mod._canonical_receiver_for("nonesuch", _KNOWN_FOR_FOLD) is None
    assert mod._canonical_receiver_for("", _KNOWN_FOR_FOLD) is None
    assert mod._canonical_receiver_for("ax", ["a-x-em", "a_x"]) is None


def test_unresolved_error_names_canonical_id() -> None:
    import io
    import contextlib

    mod = _load_dispatcher_module()
    mod._known_receiver_ids = lambda: list(_KNOWN_FOR_FOLD)
    mod._receiver_repo_key = lambda to: "repos.some_sibling"
    mod._is_central_receiver = lambda to: False
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        rc = mod._print_receiver_unresolved_error("coordinator-content-repo")
    assert rc == 1
    assert "'coordinator-content-repo-em'" in buf.getvalue() and "Did you mean" in buf.getvalue()
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        mod._print_receiver_unresolved_error("nonesuch")
    assert "Did you mean" not in buf.getvalue()



def test_topic_is_folded_to_lowercase_when_that_makes_a_valid_slug() -> None:
    mod = _load_dispatcher_module()
    assert mod._fold_topic("My-Topic") == "my-topic"
    assert mod._fold_topic("ok-topic") == "ok-topic"
    assert mod._fold_topic("Bad/Topic") == "Bad/Topic"
    assert mod._fold_topic("../X") == "../X"
    assert mod._fold_topic(None) is None


def test_draft_body_file_composes_a_sendable_body() -> None:
    name = "test_draft_body_file_composes_a_sendable_body"
    agent_klabauter_root = _resolve_test_agent_klabauter_root()
    if agent_klabauter_root is None:
        skip_test(name, "the engine root is unresolvable on this machine")
        return
    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        claude_home = os.path.join(tmpdir, "claude_home")
        os.makedirs(claude_home, exist_ok=True)
        mock_impl = _make_mock_machine_local(tmpdir, None)
        _write_registry_toml(claude_home, {_repo_key_for("claude-central-em"): claude_home, _repo_key_for("sender_repo-em"): sender_repo})
        env = {
            "MACHINE_LOCAL_IMPL": mock_impl,
            "CLAUDE_HOME": claude_home,
            "COORDINATOR_SETTINGS_HOME": claude_home,
            "COORDINATOR_ENGINE_ROOT": agent_klabauter_root,
        }
        body_path = os.path.join(tmpdir, "body.md")
        with open(body_path, "w", encoding="utf-8") as f:
            f.write("Real body text for the memo.")
        result = _run_dispatcher_in_repo(
            sender_repo,
            ["draft", "Body-File-Topic", "--kind", "fyi", "--to", "claude-central-em",
             "--title", "Body file memo", "--body-file", body_path],
            env=env,
        )
        assert result.returncode == 0, f"{name}: {result.returncode} {result.stdout!r} {result.stderr!r}"
        outbox_path = os.path.join(sender_repo, ".coordinator-local", "memo-outbox", "body-file-topic.md")
        with open(outbox_path, encoding="utf-8") as f:
            content = f.read()
        assert "Real body text for the memo." in content, content
        assert "Compose your memo body here" not in content, content
