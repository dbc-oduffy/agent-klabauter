"""
test_cross_repo_memo_roundtrip.py — tests for the `send` verb (C3, restored 2026-08-25).

Spec backlink: docs/plans/2026-08-25-memo-send-three-writes-and-one-commit-th.md § C3

Purpose: `send` was killed 2026-08-23 alongside `memo.send` (PM ruling: a killed op
dies outright, no stub) and came back as a bare forwarder once `memo.send` was
rebuilt (C2) with a NEW, narrower contract — `dry_run` + `topic` only, everything
else read off the already-staged `.coordinator-local/memo-outbox/<topic>.md` draft. This file
is a fresh fixture, not a restoration of the pre-kill `test_cross_repo_memo_
roundtrip.py` (which asserted the retired campaign/self-receipt/legacy-flag
machinery against the old title/body/kind wire params — none of that comes back,
CLAUDE.md § brightline "kill means kill forever").

Covers:
  - `send <topic>` delivers a staged draft: receiver-side file lands committed in
    the receiver repo, the sender-side draft moves to .coordinator-local/memo-outbox/sent/,
    one sent record is written (no shared ledger), and stdout names the receiver-side path.
  - `send <topic>` with no staged draft hard-errors (no direct-write fallback —
    DR-210) and does not touch either repo.
  - `send` topic-slug validation happens before any engine call (exit 2, no
    subprocess needed to observe it).
  - There is NO legacy one-shot flag form for send: `--to`/`--title`/etc. are not
    recognised anywhere on this CLI's argument surface (DR-210).

Fixture shape mirrors test_cross_repo_memo_draft.py (CLAUDE_HOME env var for
isolation, MACHINE_LOCAL_IMPL env var for the DoE-side machine-local stub, an
isolated registry.toml for the engine's own registry read, _run_dispatcher_in_repo
subprocess helper, real-op sites SKIP loud when the engine root is unresolvable
rather than degrading silently — the Director of Engineering review, 2026-07-17).

Run with: python3 -m pytest coordinator/bin/test_cross_repo_memo_roundtrip.py
"""

from __future__ import annotations

import glob
import json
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


def _bin_dir() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def _script_path() -> str:
    return os.path.join(_bin_dir(), "cross-repo-memo.py")


def _python() -> str:
    return sys.executable


def _sibling_content_root_probe() -> str:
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
    try:
        from coordinator_core.testing.content_root import resolve_content_root

        root = resolve_content_root()
    except Exception:
        root = ""
    if root and os.path.isdir(root):
        return root
    return _sibling_content_root_probe()


_CONTENT_ROOT_FOR_TESTS = _resolve_content_root_for_tests()

# trap: written into os.environ at import, this outlived the module and answered for `repos.content_root` in every later
# test of the same process.
@pytest.fixture(autouse=True)
def _content_root_env(monkeypatch):
    if _CONTENT_ROOT_FOR_TESTS and "REPO_CONTENT_ROOT" not in os.environ:
        monkeypatch.setenv("REPO_CONTENT_ROOT", _CONTENT_ROOT_FOR_TESTS)


def _with_content_root(env: dict) -> dict:
    if "REPO_CONTENT_ROOT" not in env and _CONTENT_ROOT_FOR_TESTS:
        env = {**env, "REPO_CONTENT_ROOT": _CONTENT_ROOT_FOR_TESTS}
    # The isolated registry reads as a consumer box, where memos default off.
    return {"MACHINE_LOCAL_COORDINATOR_FEATURE_CROSS_REPO_MEMOS": "on", **env}


def skip_test(name: str, reason: str) -> None:
    global TESTS_SKIPPED
    TESTS_SKIPPED += 1
    msg = f"  SKIP: {name} — {reason}"
    SKIPS.append(msg)
    print(msg)


def _resolve_test_agent_klabauter_root() -> str | None:
    lib_dir = os.path.join(_bin_dir(), "lib")
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    import cc_invoke  # noqa: E402 (late import after sys.path manipulation)

    try:
        root = cc_invoke._resolve_agent_klabauter_root()
    except RuntimeError:
        return None

    root_registry_map = os.path.join(root, "coordinator_core", "ops", "_registry_map.py")
    try:
        with open(root_registry_map, encoding="utf-8") as f:
            if '"memo.send"' not in f.read():
                return None
    except OSError:
        return None
    return root


def _write_registry_toml(settings_home: str, entries: dict) -> None:
    reg_dir = os.path.join(settings_home, "machine-local")
    os.makedirs(reg_dir, exist_ok=True)
    with open(os.path.join(reg_dir, "registry.toml"), "w", encoding="utf-8") as f:
        for key, path in entries.items():
            f.write(f'"{key}" = {json.dumps(path)}\n')


def _repo_key_for(to: str) -> str:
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


def _make_git_repo(parent_dir: str, name: str, branch: str | None = None) -> str:
    repo_dir = os.path.join(parent_dir, name)
    os.makedirs(repo_dir)
    init = ["git", "init"] + (["-b", branch] if branch else []) + [repo_dir]
    git_setup.run(init, capture_output=True, check=False)
    git_setup.run(
        ["git", "-C", repo_dir, "config", "user.email", "test@test.com"],
        capture_output=True, check=False,
    )
    git_setup.run(
        ["git", "-C", repo_dir, "config", "user.name", "Test"],
        capture_output=True, check=False,
    )
    seed_path = os.path.join(repo_dir, ".seed")
    with open(seed_path, "w", encoding="utf-8") as f:
        f.write("seed\n")
    git_setup.run(["git", "-C", repo_dir, "add", "-A"], capture_output=True, check=False)
    git_setup.run(
        ["git", "-C", repo_dir, "commit", "-m", "seed"],
        capture_output=True, check=False,
    )
    return repo_dir


def _run_dispatcher_in_repo(
    repo_dir: str, args: list[str], env: dict, stdin_text: str = ""
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [_python(), _script_path()] + args,
        env={**os.environ, **_with_content_root(env)},
        capture_output=True,
        text=True,
        input=stdin_text,
        cwd=repo_dir,
    )


def _fixture_envs(tmpdir: str, sender_repo: str, receiver_repo: str) -> tuple[dict, str]:
    claude_home = os.path.join(tmpdir, "claude_home")
    os.makedirs(claude_home, exist_ok=True)
    mock_impl = _make_mock_machine_local(tmpdir, None)
    _write_registry_toml(
        claude_home,
        {
            _repo_key_for("claude-central-em"): receiver_repo,
            _repo_key_for("sender-repo-em"): sender_repo,
        },
    )
    env = {
        "MACHINE_LOCAL_IMPL": mock_impl,
        "CLAUDE_HOME": claude_home,
        "COORDINATOR_SETTINGS_HOME": claude_home,
    }
    return env, claude_home


def test_send_delivers_staged_draft() -> None:
    name = "test_send_delivers_staged_draft"

    agent_klabauter_root = _resolve_test_agent_klabauter_root()
    if agent_klabauter_root is None:
        skip_test(name, "the engine root is unresolvable on this machine — cannot exercise the real memo.send op")
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        # A receiver on a clean `main` is switched onto its day branch, so the memo lands in
        # its working tree; any other branch takes the ref-direct landing (commit 29cb67cd66,
        # `_receiver_landing`), which leaves the working tree untouched. A bare `git init`
        # branch follows the host's init.defaultBranch, so pin it.
        receiver_repo = _make_git_repo(tmpdir, "receiver_repo", branch="main")
        # memo.send builds the delivery on the receiver's fetched upstream tip, so the receiver
        # needs a push remote whose `main` it has fetched.
        origin = os.path.join(tmpdir, "receiver_origin.git")
        git_setup.run(["git", "init", "--bare", "-b", "main", origin], capture_output=True, check=True)
        git_setup.run(["git", "-C", receiver_repo, "remote", "add", "origin", origin], capture_output=True, check=True)
        subprocess.run(["git", "-C", receiver_repo, "push", "-u", "origin", "main"], capture_output=True, check=True)
        env, _ = _fixture_envs(tmpdir, sender_repo, receiver_repo)
        env["COORDINATOR_ENGINE_ROOT"] = agent_klabauter_root

        draft_result = _run_dispatcher_in_repo(
            sender_repo,
            [
                "draft", "roundtrip-topic",
                "--to", "claude-central-em",
                "--title", "Roundtrip send test memo",
                "--summary", "A test summary for the send roundtrip",
                # --kind is REQUIRED in practice even though `draft` treats it as
                # optional: memo.send refuses a draft without it ("draft is missing
                # required field 'kind'"). Omitting it made this test assert a
                # workflow the op cannot complete. The draft/send asymmetry is filed
                # separately -- a draft you cannot send is a trap, not a default.
                "--kind", "fyi",
            ],
            env=env,
        )
        if draft_result.returncode != 0:
            raise AssertionError(f"{name}: draft setup failed: exit {draft_result.returncode}, stderr={draft_result.stderr!r}")

        outbox_path = os.path.join(sender_repo, ".coordinator-local", "memo-outbox", "roundtrip-topic.md")
        if not os.path.isfile(outbox_path):
            raise AssertionError(f"{name}: outbox file missing after draft: {outbox_path}")

        # memo.send refuses a draft whose body is still memo.draft's placeholder comments.
        with open(outbox_path, "a", encoding="utf-8") as f:
            f.write("\nRoundtrip send body\n")

        send_result = _run_dispatcher_in_repo(
            sender_repo, ["send", "roundtrip-topic"], env=env,
        )
        if send_result.returncode != 0:
            raise AssertionError(
                f"{name}: send exited {send_result.returncode}: "
                f"stdout={send_result.stdout!r} stderr={send_result.stderr!r}"
            )

        if "Receiver-side:" not in send_result.stdout or "not materialized" in send_result.stdout:
            raise AssertionError(f"{name}: a delivered memo must report 'Receiver-side:'. stdout={send_result.stdout!r}")

        # The delivery is a commit anchored under refs/coordinator/inbox/<file>/<sha> and
        # materialized in the receiver's worktree; the push is owed to the push-pending sweep.
        anchors = subprocess.run(
            ["git", "-C", receiver_repo, "for-each-ref", "--format=%(refname)", "refs/coordinator/inbox/"],
            capture_output=True, text=True, check=False,
        ).stdout.split()
        anchors = [a for a in anchors if "roundtrip-topic.md/" in a]
        if len(anchors) != 1:
            raise AssertionError(f"{name}: expected one inbox anchor for roundtrip-topic, found: {anchors}")
        fname, _, delivery_sha = anchors[0][len("refs/coordinator/inbox/"):].partition("/")
        tree = subprocess.run(
            ["git", "-C", receiver_repo, "ls-tree", "-r", "--name-only", delivery_sha],
            capture_output=True, text=True, check=False,
        ).stdout.split()
        if f"cross-repo/inbox/{fname}" not in tree:
            raise AssertionError(f"{name}: delivery commit {delivery_sha} does not carry the memo: {tree}")
        if not os.path.isfile(os.path.join(receiver_repo, "cross-repo", "inbox", fname)):
            raise AssertionError(f"{name}: the memo must be materialized in the receiver's worktree")

        if os.path.exists(outbox_path):
            raise AssertionError(f"{name}: outbox draft should be gone after send (moved to sent/): {outbox_path}")
        sent_path = os.path.join(sender_repo, ".coordinator-local", "memo-outbox", "sent", "roundtrip-topic.md")
        if not os.path.isfile(sent_path):
            raise AssertionError(f"{name}: sent/ copy missing: {sent_path}")

        outbox_dir = os.path.join(sender_repo, ".coordinator-local", "memo-outbox")
        if os.path.exists(os.path.join(outbox_dir, "sent-ledger.jsonl")):
            raise AssertionError(f"{name}: a shared sent-ledger.jsonl must not be written")
        records = glob.glob(os.path.join(outbox_dir, "sent-records", "*", "*-roundtrip-topic-*.json"))
        if len(records) != 1:
            raise AssertionError(f"{name}: expected one sent record for roundtrip-topic, found: {records}")
        with open(records[0], encoding="utf-8") as f:
            row = json.load(f)
        if row.get("topic") != "roundtrip-topic":
            raise AssertionError(f"{name}: sent record has the wrong topic: {row}")

        sender_log = subprocess.run(
            ["git", "-C", sender_repo, "log", "--oneline", "-1"],
            capture_output=True, text=True, check=False,
        )
        if "roundtrip-topic" not in sender_log.stdout and "memo.send" not in sender_log.stdout:
            raise AssertionError(f"{name}: sender-side receipt commit not found: {sender_log.stdout!r}")


def test_send_missing_draft_hard_errors() -> None:
    name = "test_send_missing_draft_hard_errors"

    agent_klabauter_root = _resolve_test_agent_klabauter_root()
    if agent_klabauter_root is None:
        skip_test(name, "the engine root is unresolvable on this machine — cannot exercise the real memo.send op")
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        receiver_repo = _make_git_repo(tmpdir, "receiver_repo")
        env, _ = _fixture_envs(tmpdir, sender_repo, receiver_repo)
        env["COORDINATOR_ENGINE_ROOT"] = agent_klabauter_root

        result = _run_dispatcher_in_repo(
            sender_repo, ["send", "no-such-staged-topic"], env=env,
        )

        if result.returncode == 0:
            raise AssertionError(f"{name}: send of a never-drafted topic should hard-error, got exit 0")

        inbox_dir = os.path.join(receiver_repo, "cross-repo", "inbox")
        if os.path.isdir(inbox_dir) and os.listdir(inbox_dir):
            raise AssertionError(f"{name}: receiver inbox should be untouched on a missing-draft refusal: {os.listdir(inbox_dir)}")


def test_send_invalid_topic_slug_exits_2() -> None:
    name = "test_send_invalid_topic_slug_exits_2"

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        claude_home = os.path.join(tmpdir, "claude_home")
        os.makedirs(claude_home, exist_ok=True)
        mock_impl = _make_mock_machine_local(tmpdir, None)
        env = {"MACHINE_LOCAL_IMPL": mock_impl, "CLAUDE_HOME": claude_home}

        result = _run_dispatcher_in_repo(
            sender_repo, ["send", "Not_A_Valid_Slug!"], env=env,
        )

        if result.returncode != 2:
            raise AssertionError(f"{name}: invalid topic slug should exit 2, got {result.returncode}. stderr={result.stderr!r}")


def test_send_has_no_legacy_oneshot_flags() -> None:
    name = "test_send_has_no_legacy_oneshot_flags"

    import importlib.util
    from importlib.machinery import SourceFileLoader

    loader = SourceFileLoader("cross_repo_memo", _script_path())
    spec = importlib.util.spec_from_loader("cross_repo_memo", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)

    legacy_parser = mod._build_legacy_parser()
    legacy_flags = {opt for action in legacy_parser._actions for opt in action.option_strings}
    forbidden = {"--to", "--title", "--body-file", "--campaign-to", "--summary", "--dry-run"}
    leaked = forbidden & legacy_flags
    if leaked:
        raise AssertionError(f"{name}: legacy parser should carry none of the one-shot send flags, found: {leaked}")

    combined_parser = mod._build_combined_parser(for_help=True)
    send_subparser = combined_parser._subparsers._group_actions[0].choices.get("send")
    if send_subparser is None:
        raise AssertionError(f"{name}: 'send' subparser should exist on the combined parser")
    send_flags = {opt for action in send_subparser._actions for opt in action.option_strings}
    leaked_send = forbidden & send_flags
    if leaked_send:
        raise AssertionError(f"{name}: 'send' subparser should take only TOPIC, found flags: {leaked_send}")


def test_send_partial_delivery_exits_1() -> None:
    name = "test_send_partial_delivery_exits_1"

    import argparse
    import importlib.util
    from importlib.machinery import SourceFileLoader

    loader = SourceFileLoader("cross_repo_memo_partial", _script_path())
    spec = importlib.util.spec_from_loader("cross_repo_memo_partial", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)

    mod._current_repo_root = lambda: "/fake/sender/repo"
    mod._warn_if_unregistered_sender = lambda: None

    def _fake_route_mutation(op, params, sender_root, legacy_send):
        return {
            "exit_code": 0,
            "acted": [
                {
                    "id": "/fake/receiver/repo/cross-repo/inbox/2026-08-25-roundtrip-topic.md",
                    "sender_committed": False,
                    "sender_commit_stderr": "fatal: unable to write new index file",
                }
            ],
        }

    if _bin_dir() not in sys.path:
        sys.path.insert(0, _bin_dir())
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    import cc_invoke as _cc_invoke_real

    original_route_mutation = _cc_invoke_real.route_mutation
    _cc_invoke_real.route_mutation = _fake_route_mutation
    try:
        args = argparse.Namespace(topic="roundtrip-topic")
        rc = mod._cmd_send(args)
    finally:
        _cc_invoke_real.route_mutation = original_route_mutation

    if rc != 1:
        raise AssertionError(f"{name}: sender_committed=False should exit 1, got {rc}")


def test_draft_title_with_newline_refused() -> None:
    name = "test_draft_title_with_newline_refused"

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        claude_home = os.path.join(tmpdir, "claude_home")
        os.makedirs(claude_home, exist_ok=True)
        mock_impl = _make_mock_machine_local(tmpdir, None)
        env = {"MACHINE_LOCAL_IMPL": mock_impl, "CLAUDE_HOME": claude_home}

        result = _run_dispatcher_in_repo(
            sender_repo,
            [
                "draft", "newline-title-topic",
                "--to", "claude-central-em",
                "--title", "line one\nline two",
                "--kind", "fyi",
            ],
            env=env,
        )

        if result.returncode != 2:
            raise AssertionError(
                f"{name}: newline-bearing --title should exit 2, got "
                f"{result.returncode}. stdout={result.stdout!r} stderr={result.stderr!r}"
            )
        if "--title" not in result.stderr or "newline" not in result.stderr:
            raise AssertionError(f"{name}: refusal message should name --title and newline: {result.stderr!r}")

        outbox_path = os.path.join(sender_repo, ".coordinator-local", "memo-outbox", "newline-title-topic.md")
        if os.path.exists(outbox_path):
            raise AssertionError(f"{name}: no draft should be written on a refused --title: {outbox_path}")


def test_draft_summary_and_summary_file_mutually_exclusive() -> None:
    name = "test_draft_summary_and_summary_file_mutually_exclusive"

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        claude_home = os.path.join(tmpdir, "claude_home")
        os.makedirs(claude_home, exist_ok=True)
        mock_impl = _make_mock_machine_local(tmpdir, None)
        env = {"MACHINE_LOCAL_IMPL": mock_impl, "CLAUDE_HOME": claude_home}

        summary_file = os.path.join(tmpdir, "summary.txt")
        with open(summary_file, "w", encoding="utf-8") as f:
            f.write("a summary from a file")

        result = _run_dispatcher_in_repo(
            sender_repo,
            [
                "draft", "dual-summary-topic",
                "--to", "claude-central-em",
                "--title", "A one-line title",
                "--summary", "an inline summary",
                "--summary-file", summary_file,
                "--kind", "fyi",
            ],
            env=env,
        )

        if result.returncode != 2:
            raise AssertionError(
                f"{name}: --summary + --summary-file together should exit 2, got "
                f"{result.returncode}. stdout={result.stdout!r} stderr={result.stderr!r}"
            )
        if "mutually exclusive" not in result.stderr:
            raise AssertionError(f"{name}: refusal should name mutual exclusion: {result.stderr!r}")


def test_draft_summary_file_resolves_into_draft() -> None:
    name = "test_draft_summary_file_resolves_into_draft"

    agent_klabauter_root = _resolve_test_agent_klabauter_root()
    if agent_klabauter_root is None:
        skip_test(name, "the engine root is unresolvable on this machine — cannot exercise the real memo.draft op")
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        sender_repo = _make_git_repo(tmpdir, "sender_repo")
        receiver_repo = _make_git_repo(tmpdir, "receiver_repo")
        env, _ = _fixture_envs(tmpdir, sender_repo, receiver_repo)
        env["COORDINATOR_ENGINE_ROOT"] = agent_klabauter_root

        summary_file = os.path.join(tmpdir, "summary.txt")
        summary_text = "a summary carrying a \"quote\" that a file leg makes lossless"
        with open(summary_file, "w", encoding="utf-8") as f:
            f.write(summary_text)

        draft_result = _run_dispatcher_in_repo(
            sender_repo,
            [
                "draft", "summary-file-topic",
                "--to", "claude-central-em",
                "--title", "Summary-file resolution test memo",
                "--summary-file", summary_file,
                "--kind", "fyi",
            ],
            env=env,
        )
        if draft_result.returncode != 0:
            raise AssertionError(
                f"{name}: draft with --summary-file failed: exit {draft_result.returncode}, "
                f"stdout={draft_result.stdout!r} stderr={draft_result.stderr!r}"
            )

        outbox_path = os.path.join(sender_repo, ".coordinator-local", "memo-outbox", "summary-file-topic.md")
        if not os.path.isfile(outbox_path):
            raise AssertionError(f"{name}: outbox file missing after draft: {outbox_path}")
        with open(outbox_path, encoding="utf-8") as f:
            content = f.read()
        yaml_escaped_summary = summary_text.replace('"', '\\"')
        if yaml_escaped_summary not in content:
            raise AssertionError(
                f"{name}: draft frontmatter should carry the file-sourced summary "
                f"(YAML-escaped): {content!r}"
            )


# ---------------------------------------------------------------------------
# Test 9 — AC4 (docs/plans/2026-09-07-a-claim-is-written-twice-and-nothing-
# compares-them.md, P026-C1): the `sender_unattributed` post-send notice's
# cause is MEASURED from `attributable_session_id_with_source` (source /
# warm / pid), not one hardcoded sentence claiming "engine env and caller
# both unresolved" regardless of which case actually held.
#
# Same in-process unit pattern as Test 5 (`route_mutation`'s return envelope
# is the one seam `_cmd_send` reads for this branch — faking it exercises
# the CLI's own contract, not arithmetic it should compute itself). The
# `attributable_session_id_with_source` import inside `_cmd_send` is a
# late/inline import, so patching the source attribute on
# `coordinator_core.session.core` before calling `_cmd_send` is what the
# call actually resolves against.
# ---------------------------------------------------------------------------

def test_send_sender_unattributed_notice_names_measured_cause() -> None:
    name = "test_send_sender_unattributed_notice_names_measured_cause"

    import argparse
    import importlib.util
    import sys as _sys
    from importlib.machinery import SourceFileLoader

    import coordinator_core.session.core as session_core

    loader = SourceFileLoader("cross_repo_memo_unattributed", _script_path())
    spec = importlib.util.spec_from_loader("cross_repo_memo_unattributed", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)

    mod._current_repo_root = lambda: "/fake/sender/repo"
    mod._warn_if_unregistered_sender = lambda: None

    if _bin_dir() not in _sys.path:
        _sys.path.insert(0, _bin_dir())
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    import cc_invoke as _cc_invoke_real

    def _fake_route_mutation(op, params, sender_root, legacy_send):
        return {
            "exit_code": 0,
            "acted": [
                {
                    "id": "/fake/receiver/repo/cross-repo/inbox/2026-08-25-roundtrip-topic.md",
                    "sender_unattributed": True,
                    "anchored": True,
                }
            ],
        }

    original_route_mutation = _cc_invoke_real.route_mutation
    _cc_invoke_real.route_mutation = _fake_route_mutation

    original_resolution_fn = session_core.attributable_session_id_with_source
    try:
        session_core.attributable_session_id_with_source = (
            lambda cwd=None: session_core.SessionIdResolution(
                session_id="", source=session_core.SOURCE_UNRESOLVED, warm=False, pid=4242
            )
        )
        args = argparse.Namespace(topic="roundtrip-topic")
        rc, stderr_text = _capture_cmd_send_stderr(mod, args)
    finally:
        session_core.attributable_session_id_with_source = original_resolution_fn
        _cc_invoke_real.route_mutation = original_route_mutation

    if rc != 0:
        raise AssertionError(f"{name}: sender_unattributed is not a failure, expected exit 0, got {rc}")
    if "engine env and caller both unresolved" in stderr_text:
        raise AssertionError(
            f"{name}: the old hardcoded sentence must not appear — the cause is "
            f"measured, not asserted: {stderr_text!r}"
        )
    if "pid 4242" not in stderr_text:
        raise AssertionError(
            f"{name}: the notice should name the resolving pid from the measured "
            f"resolution: {stderr_text!r}"
        )
    if "cold env-tier chain" not in stderr_text:
        raise AssertionError(
            f"{name}: an unresolved, cold resolution should be named as such: {stderr_text!r}"
        )


def _capture_cmd_send_stderr(mod, args) -> "tuple[int, str]":
    import contextlib
    import io

    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        rc = mod._cmd_send(args)
    return rc, buf.getvalue()
