"""
Tests for coordinator_core.ops.fleet.memo_send — memo.send MUTATING op
(rebuilt 2026-08-25, three-write shape).

C2 test surface (docs/plans/2026-08-25-memo-send-three-writes-and-one-commit-th.md § C2):
  - param validation: dry_run type, unknown params rejected, topic slug
  - dry_run vs act envelope shape
  - missing/malformed staged draft -> setup error
  - end-to-end delivery: receiver-inbox write+commit, sent/ stamp, ledger row,
    original draft removed, sender-side commit — AC1, AC2
  - AC3: receiver-side commit runs no hook and no git spawn; the receiver's
    index records the delivery (`git status --porcelain` clean)
  - AC4: a declining commit_authored_new_file fails loud, no sender-side
    receipt written (never falls back to a spawning/hook-running commit)
  - AC6: inbox collision refused on both legs (pre-check AND O_EXCL) independently
  - AC8: op reachable through _registry_map / ipc._REGISTRY

Harness: asyncio-free — `_memo_send` is a plain sync function (unlike the
killed original's async handler); called directly.
Pattern: real temp git repos for sender + receiver (git plumbing under test);
CLAUDE_HOME monkeypatched for machine-local registry isolation.
"""

from __future__ import annotations

import datetime
import json
import subprocess
from pathlib import Path

from types import SimpleNamespace

import pytest

from coordinator_core.frontmatter.primitives import split_frontmatter, read_fm_field_unquoted
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops.ceremony import git_native
from coordinator_core.ops.fleet import memo_send as memo_send_module
from coordinator_core.ops.fleet import _memo_anchor as anchor_module
from coordinator_core.ops.fleet._memo_anchor import (
    ANCHOR_REF_PREFIX,
    anchor_names,
    resolve_anchor,
    write_anchor,
)
from coordinator_core.ops.fleet.memo_send import (
    _CHECK_DELIVERIES_KNOWN_PARAM_KEYS,
    _KNOWN_PARAM_KEYS,
    _MODE,
    _VERDICT_GONE,
    _VERDICT_NOT_CHECKABLE,
    _VERDICT_RESTORABLE,
    _VERDICT_VERIFIED,
    _memo_check_deliveries,
    _memo_send,
    _validate_send_params,
)
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


# ---------------------------------------------------------------------------
# Git repo factories
# ---------------------------------------------------------------------------

def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return git_setup.run(
        ["git"] + list(args), cwd=str(repo), capture_output=True, check=check,
        **no_console_creationflags(),
    )


def _make_sender_git_repo(tmp_path: Path) -> Path:
    root = tmp_path / "sender-repo"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@agent-klabauter.test")
    _git(root, "config", "user.name", "AgentKlabauterTest")
    _git(root, "config", "commit.gpgsign", "false")
    (root / ".gitkeep").write_text("", encoding="utf-8")
    _git(root, "add", ".gitkeep")
    _git(root, "commit", "-m", "init")
    return root


def _make_receiver_git_repo(tmp_path: Path, name: str = "receiver-repo") -> Path:
    root = tmp_path / name
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@agent-klabauter.test")
    _git(root, "config", "user.name", "AgentKlabauterTest")
    _git(root, "config", "commit.gpgsign", "false")
    inbox = root / "cross-repo" / "inbox"
    inbox.mkdir(parents=True)
    (inbox / ".gitkeep").write_text("", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "init receiver")
    bare = tmp_path / f"{name}-origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    _git(root, "remote", "add", "origin", str(bare))
    _git(root, "push", "-q", "origin", "main")
    _git(root, "checkout", "-q", "-b", "work/test/2026-11-16")
    _git(root, "push", "-q", "origin", "work/test/2026-11-16")
    return root


def _advance_tracking_past_local(tmp_path: Path, receiver: Path, branch: str) -> None:
    """Move `branch`'s upstream ahead and fetch it, leaving the receiver's local branch behind
    its tracking tip, the shape whose delivery is object-only and pinned."""
    bare = tmp_path / f"{receiver.name}-origin.git"
    peer = tmp_path / "advance-peer"
    _git(tmp_path, "clone", "-q", "-b", branch, str(bare), str(peer))
    _git(peer, "config", "user.email", "peer@agent-klabauter.test")
    _git(peer, "config", "user.name", "Peer")
    (peer / "upstream-only.txt").write_text("upstream\n", encoding="utf-8")
    _git(peer, "add", "-A")
    _git(peer, "commit", "-q", "-m", "upstream moves on")
    _git(peer, "push", "-q", "origin", branch)
    _git(receiver, "fetch", "-q", "origin")


def _pending_records(sender: Path) -> list:
    """The push-pending records `sender`'s outbox owes the warm engine."""
    from coordinator_core.ops.fleet import _memo_push_pending

    return _memo_push_pending.list_pending(sender)


def _delivered_text(receiver: Path, filename_suffix: str = ".md") -> str:
    """The bytes of the one memo anchored in `receiver`'s object store: a
    delivery never writes the receiver's worktree, so the anchor is where the
    delivered content is read back from."""
    common_dir = resolve_git_common_dir(receiver)
    blobs = [
        resolve_anchor(common_dir, bsha)
        for fname, _csha, bsha in anchor_names(common_dir)
        if fname.endswith(filename_suffix)
    ]
    assert len(blobs) == 1, blobs
    return blobs[0].decode("utf-8")


# ---------------------------------------------------------------------------
# Registry fixture (mirrors sibling memo.* test files' _make_claude_home)
# ---------------------------------------------------------------------------

def _make_claude_home(tmp_path: Path, receiver_repos: dict[str, Path]) -> Path:
    claude_home = tmp_path / "claude-home"
    machine_local = claude_home / ".agent-coordinator-settings" / "machine-local"
    machine_local.mkdir(parents=True)
    (machine_local / "registry.toml").write_text("schema = 1\n", encoding="utf-8")
    lines = []
    for key_suffix, repo_path in receiver_repos.items():
        toml_val = str(repo_path).replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'"repos.{key_suffix}" = "{toml_val}"')
    (machine_local / "registry.local.toml").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    return claude_home


def _write_draft(
    sender_repo: Path, topic: str, *,
    to: str = "example-retrieval-repo-em", title: str = "A test memo",
    summary: str = "a one-line summary", kind: str = "fyi",
    sent_by: str = "d218a65c-2c5b-472e-879c-ae9ed1747030",
    body: str = "Body prose.\n",
    track: bool = True,
) -> Path:
    outbox = sender_repo / "state" / "memo-outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    draft_path = outbox / f"{topic}.md"
    content = (
        "---\n"
        f'title: "{title}"\n'
        'from: "agent-klabauter-engine"\n'
        f'to: "{to}"\n'
        "created: 2026-08-25\n"
        "status: draft\n"
        "delivery_mode: receiver-repo\n"
        f'summary: "{summary}"\n'
        f'kind: "{kind}"\n'
        f'sent_by: "{sent_by}"\n'
        "---\n\n"
        f"{body}"
    )
    draft_path.write_text(content, encoding="utf-8", newline="\n")
    # A staged outbox draft is tracked at rest (memo.draft's own commit
    # happens elsewhere in the real workflow) — commit_scoped's deletion
    # leg needs `state/memo-outbox/<topic>.md` to already be a KNOWN path
    # for `git add -- <deleted-path>` to recognize its removal.
    if track:
        _git(sender_repo, "add", "--", f"state/memo-outbox/{topic}.md")
        _git(sender_repo, "commit", "-m", f"stage draft {topic}")
    return draft_path


# new-root staging helper. `_write_draft`
# only ever stages at the retired `state/memo-outbox/` root, so no test in
# this file exercised `_draft_path`'s new-root branch of the dual-root
# resolution memo.send depends on (Finding 2).
def _write_new_root_draft(
    sender_repo: Path, topic: str, *,
    to: str = "example-retrieval-repo-em", title: str = "A test memo",
    summary: str = "a one-line summary", kind: str = "fyi",
    sent_by: str = "d218a65c-2c5b-472e-879c-ae9ed1747030",
    body: str = "Body prose.\n",
) -> Path:
    outbox = sender_repo / ".coordinator-local" / "memo-outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    draft_path = outbox / f"{topic}.md"
    content = (
        "---\n"
        f'title: "{title}"\n'
        'from: "agent-klabauter-engine"\n'
        f'to: "{to}"\n'
        "created: 2026-08-25\n"
        "status: draft\n"
        "delivery_mode: receiver-repo\n"
        f'summary: "{summary}"\n'
        f'kind: "{kind}"\n'
        f'sent_by: "{sent_by}"\n'
        "---\n\n"
        f"{body}"
    )
    draft_path.write_text(content, encoding="utf-8", newline="\n")
    return draft_path


def _base_params(**overrides) -> dict:
    params = {"dry_run": True, "topic": "some-topic"}
    params.update(overrides)
    return params


# ---------------------------------------------------------------------------
# Param validation
# ---------------------------------------------------------------------------

class TestValidateSendParams:
    def test_dry_run_must_be_bool(self) -> None:
        result = _validate_send_params({"dry_run": "yes", "topic": "x"})
        assert isinstance(result, dict)
        assert result["exit_code"] == 1

    def test_omitted_dry_run_defaults_false(self) -> None:
        assert _validate_send_params({"topic": "a-topic"}) == (False, "a-topic")

    def test_unknown_param_rejected(self) -> None:
        result = _validate_send_params({"dry_run": True, "topic": "x", "body": "nope"})
        assert isinstance(result, dict)
        assert result["exit_code"] == 1
        assert result["reason"].endswith(
            "memo.send reads every other field off the staged outbox draft. "
            "Call memo.draft with topic, to, title and kind, edit the staged "
            "draft body, then call memo.send with topic."
        )
        assert not result.get("acted")

    def test_known_param_keys_is_exactly_dry_run_and_topic(self) -> None:
        assert _KNOWN_PARAM_KEYS == frozenset({"dry_run", "topic"})

    def test_invalid_topic_slug_rejected(self) -> None:
        result = _validate_send_params({"dry_run": True, "topic": "NOT-A-SLUG!!"})
        assert isinstance(result, dict)
        assert result["exit_code"] == 1

    def test_missing_topic_rejected(self) -> None:
        result = _validate_send_params({"dry_run": True, "topic": ""})
        assert isinstance(result, dict)
        assert result["exit_code"] == 1

    def test_valid_params_pass_through(self) -> None:
        result = _validate_send_params({"dry_run": False, "topic": "a-topic"})
        assert result == (False, "a-topic")


# ---------------------------------------------------------------------------
# Missing / malformed draft
# ---------------------------------------------------------------------------

class TestMissingDraft:
    def test_no_repo_root_is_setup_error(self) -> None:
        result = _memo_send({"dry_run": True, "topic": "x"}, repo_root=None)
        assert result["exit_code"] == 1
        assert result["mode"] == _MODE

    def test_no_staged_draft_is_setup_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        result = _memo_send({"dry_run": True, "topic": "never-drafted"}, repo_root=sender_repo)
        assert result["exit_code"] == 1

    def test_draft_missing_required_field_is_setup_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        outbox = sender_repo / "state" / "memo-outbox"
        outbox.mkdir(parents=True)
        (outbox / "bad-topic.md").write_text(
            '---\ntitle: "x"\nto: "example-retrieval-repo-em"\n---\n\nbody\n',
            encoding="utf-8",
        )
        result = _memo_send({"dry_run": False, "topic": "bad-topic"}, repo_root=sender_repo)
        assert result["exit_code"] == 1

    def test_draft_with_no_prose_body_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        # Regression, coordinator-content-repo 2026-08-19: a scaffold composed and never
        # written back was delivered as frontmatter plus empty comment blocks,
        # its title advertising four items the body did not carry. Refuse at
        # the last step before the write into someone else's repo.
        sender_repo = _make_sender_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        outbox = sender_repo / "state" / "memo-outbox"
        outbox.mkdir(parents=True)
        (outbox / "bodyless.md").write_text(
            '---\n'
            'title: "Four items from one incident"\n'
            'from: "agent-klabauter-em"\n'
            'to: "example-retrieval-repo-em"\n'
            'kind: "ask"\n'
            'summary: "Four items, ranked by cost."\n'
            '---\n\n'
            "<!-- Compose your memo body here (memo.compose), then deliver it\n"
            "     via memo.send. -->\n"
            "<!-- a second block, also spanning lines,\n"
            "     with nothing but guidance inside it -->\n",
            encoding="utf-8",
        )
        result = _memo_send({"dry_run": False, "topic": "bodyless"}, repo_root=sender_repo)
        assert result["exit_code"] == 1
        assert "no prose" in capsys.readouterr().err
        # Nothing was written into the receiver's tree.
        assert result["acted"] == []

    def test_self_addressed_draft_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        outbox = sender_repo / "state" / "memo-outbox"
        outbox.mkdir(parents=True)
        (outbox / "to-self.md").write_text(
            '---\n'
            'title: "Friction I own"\n'
            'from: "agent-klabauter-em"\n'
            'to: "Project-Agent-Klabauter-EM"\n'
            'kind: "friction"\n'
            '---\n\n'
            "A real body.\n",
            encoding="utf-8",
        )
        result = _memo_send({"dry_run": False, "topic": "to-self"}, repo_root=sender_repo)
        assert result["exit_code"] == 1
        assert "SELF-ADDRESSED" in capsys.readouterr().err
        assert result["acted"] == []


# ---------------------------------------------------------------------------
# dry_run preview
# ---------------------------------------------------------------------------

class TestDryRun:
    def test_dry_run_previews_without_writing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "dry-run-topic")

        result = _memo_send({"dry_run": True, "topic": "dry-run-topic"}, repo_root=sender_repo)

        assert result["exit_code"] == 0
        assert result["dry_run"] is True
        assert len(result["candidates"]) == 1
        assert result["candidates"][0]["collision"] is False
        assert list((receiver_repo / "cross-repo" / "inbox").glob("*.md")) == []
        assert not (sender_repo / ".coordinator-local" / "memo-outbox" / "sent").exists()

    def test_unknown_receiver_is_setup_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "unknown-receiver-topic", to="nobody-em")

        result = _memo_send({"dry_run": True, "topic": "unknown-receiver-topic"}, repo_root=sender_repo)

        assert result["exit_code"] == 1


# ---------------------------------------------------------------------------
# End-to-end delivery — AC1, AC2
# ---------------------------------------------------------------------------

class TestEndToEndDelivery:
    def test_main_only_receiver_receives_the_memo_on_main(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        _git(receiver_repo, "checkout", "-q", "main")
        _git(receiver_repo, "branch", "-q", "-D", "work/test/2026-11-16")
        _git(receiver_repo, "branch", "-q", "-dr", "origin/work/test/2026-11-16")
        assert _git(receiver_repo, "branch", "-a", "--list", "*work/*").stdout.strip() == b""
        main_before = _git(receiver_repo, "rev-parse", "refs/heads/main").stdout
        monkeypatch.setenv("CLAUDE_HOME", str(_make_claude_home(tmp_path, {"project_rag": receiver_repo})))
        _write_draft(sender_repo, "main-only-topic")

        result = _memo_send({"dry_run": False, "topic": "main-only-topic"}, repo_root=sender_repo)

        assert result["exit_code"] == 0, result
        sha = result["acted"][0]["delivery_commit_sha"]
        assert _git(receiver_repo, "rev-parse", f"{sha}^").stdout == main_before
        assert _git(receiver_repo, "symbolic-ref", "HEAD").stdout.strip() == b"refs/heads/main"
        assert _git(receiver_repo, "branch", "-a", "--list", "*work/*").stdout.strip() == b""

    def test_fresh_send_on_a_local_tip_at_tracking_names_delivered(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        monkeypatch.setenv("CLAUDE_HOME", str(_make_claude_home(tmp_path, {"project_rag": receiver_repo})))
        _write_draft(sender_repo, "landed-topic")

        result = _memo_send({"dry_run": False, "topic": "landed-topic"}, repo_root=sender_repo)

        assert result["exit_code"] == 0, result
        assert result["acted"][0]["delivery_outcome"] == "delivered"
        sha = result["acted"][0]["delivery_commit_sha"]
        assert _git(receiver_repo, "rev-parse", "refs/heads/work/test/2026-11-16").stdout.decode().strip() == sha
        subject = _git(sender_repo, "log", "-1", "--format=%s").stdout.decode("utf-8").strip()
        assert subject == "memo.send: landed-topic delivered to example-retrieval-repo-em"

    def test_fresh_send_behind_tracking_materializes_and_names_delivered(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        monkeypatch.setenv("CLAUDE_HOME", str(_make_claude_home(tmp_path, {"project_rag": receiver_repo})))
        _write_draft(sender_repo, "pinned-topic")
        _advance_tracking_past_local(tmp_path, receiver_repo, "work/test/2026-11-16")

        result = _memo_send({"dry_run": False, "topic": "pinned-topic"}, repo_root=sender_repo)

        assert result["exit_code"] == 0, result
        assert result["acted"][0]["delivery_outcome"] == "delivered"
        assert len(list((receiver_repo / "cross-repo" / "inbox").glob("*pinned-topic.md"))) == 1
        subject = _git(sender_repo, "log", "-1", "--format=%s").stdout.decode("utf-8").strip()
        assert subject == "memo.send: pinned-topic delivered to example-retrieval-repo-em"

    def test_happy_path_three_writes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "happy-topic")

        result = _memo_send({"dry_run": False, "topic": "happy-topic"}, repo_root=sender_repo)

        assert result["exit_code"] == 0, result
        assert len(result["acted"]) == 1
        acted = result["acted"][0]
        assert acted["written"] is True
        assert acted["committed"] is True
        assert acted["sender_committed"] is True

        # Write 1: the receiver's local branch is at its tracking tip, so the
        # delivery lands on that branch with its worktree file and index entry.
        sha = acted["delivery_commit_sha"]
        assert len(list((receiver_repo / "cross-repo" / "inbox").glob("*.md"))) == 1
        tree = _git(receiver_repo, "ls-tree", "--name-only", f"{sha}:cross-repo/inbox")
        names = [n for n in tree.stdout.decode("utf-8").split() if n != ".gitkeep"]
        assert len(names) == 1
        assert "agent-klabauter-engine" in names[0]
        assert "happy-topic" in names[0]
        show = _git(receiver_repo, "show", f"{sha}:cross-repo/inbox/{names[0]}")
        assert show.stdout.decode("utf-8") == _delivered_text(receiver_repo)
        assert "status: open" in show.stdout.decode("utf-8")
        assert _git(receiver_repo, "rev-parse", f"{sha}^").stdout == _git(
            receiver_repo, "rev-parse", "refs/remotes/origin/main"
        ).stdout
        status = _git(receiver_repo, "status", "--porcelain")
        assert status.stdout.decode("utf-8").strip() == ""

        # Write 2: sender-side sent/ copy + ledger row (new root), original
        # draft gone from the legacy root it was staged at (`_write_draft`
        # stages at `state/memo-outbox/` -- read-compatibility proof: a
        # legacy-root draft is still found, sent, and its sent-side receipt
        # lands at the new `.coordinator-local/memo-outbox/` root).
        assert not (sender_repo / "state" / "memo-outbox" / "happy-topic.md").exists()
        sent_path = sender_repo / ".coordinator-local" / "memo-outbox" / "sent" / "happy-topic.md"
        assert sent_path.exists()
        sent_split = split_frontmatter(sent_path.read_text(encoding="utf-8"))
        assert read_fm_field_unquoted(sent_split.fm_text, "status") == "sent"
        assert read_fm_field_unquoted(sent_split.fm_text, "sent_at")
        assert read_fm_field_unquoted(sent_split.fm_text, "delivered_to")

        assert not (sender_repo / ".coordinator-local" / "memo-outbox" / "sent-ledger.jsonl").exists()
        rows = _read_sent_records(sender_repo)
        assert len(rows) == 1
        assert rows[0]["topic"] == "happy-topic"
        assert rows[0]["to"] == "example-retrieval-repo-em"
        assert rows[0]["kind"] == "fyi"
        assert rows[0]["delivery_commit_sha"]
        assert rows[0]["sent_by"] == "d218a65c-2c5b-472e-879c-ae9ed1747030"

        # Write 3: one sender-side commit covering all three paths.
        #
        # PROVEN FROM HEAD, NEVER FROM A CLEAN TREE. Both branches of
        # `git_native.commit_scoped` build their tree under a throwaway index
        # (GIT_INDEX_FILE redirected) and land it with `commit-tree` +
        # `update-ref`, deliberately leaving the SHARED index untouched --
        # mutating it would clobber the ~50 concurrent sessions this repo's
        # load norm assumes. So a correct receipt commit leaves the committed
        # paths looking staged-deleted to `git status` until something else
        # refreshes the index, and asserting a clean tree here asserts the
        # opposite of the design. HEAD's content is the actual contract.
        last_commit = _git(sender_repo, "show", "--stat", "--format=", "HEAD")
        stat_text = last_commit.stdout.decode("utf-8")
        assert "happy-topic.md" in stat_text
        assert "-happy-topic-" in stat_text
        # The three writes are IN the commit, not merely on disk beside it.
        _git(sender_repo, "cat-file", "-e", "HEAD:.coordinator-local/memo-outbox/sent/happy-topic.md")
        _git(sender_repo, "cat-file", "-e", f"HEAD:{result['acted'][0]['sent_record']}")
        gone = _git(
            sender_repo, "cat-file", "-e", "HEAD:state/memo-outbox/happy-topic.md",
            check=False,
        )
        assert gone.returncode != 0, (
            "the outbox original must be DELETED in HEAD, not merely moved on disk"
        )

    # A draft staged ONLY at
    # the new canonical root, no legacy dir present at all, so a broken
    # new-root branch of `_draft_path`'s dual-root resolution (ordering
    # flip, inverted existence check) cannot hide behind the legacy leg.
    def test_happy_path_finds_sends_and_moves_a_new_root_draft(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_new_root_draft(sender_repo, "new-root-topic")

        # Precondition: no legacy dir exists at all -- resolution must find
        # this draft purely off the new root.
        assert not (sender_repo / "state" / "memo-outbox").exists()

        result = _memo_send({"dry_run": False, "topic": "new-root-topic"}, repo_root=sender_repo)

        assert result["exit_code"] == 0, result
        acted = result["acted"][0]
        assert acted["written"] is True
        assert acted["committed"] is True
        assert acted["sender_committed"] is True

        assert acted["push_pending_record"]
        tree = _git(
            receiver_repo, "ls-tree", "--name-only",
            f"{acted['delivery_commit_sha']}:cross-repo/inbox",
        )
        assert any("new-root-topic" in n for n in tree.stdout.decode("utf-8").split())

        # The original new-root draft is gone, moved to the new-root sent/.
        assert not (sender_repo / ".coordinator-local" / "memo-outbox" / "new-root-topic.md").exists()
        sent_path = sender_repo / ".coordinator-local" / "memo-outbox" / "sent" / "new-root-topic.md"
        assert sent_path.exists()
        rows = _read_sent_records(sender_repo)
        assert any(r["topic"] == "new-root-topic" for r in rows), rows

    def _send_draft_without_sent_by(self, tmp_path, monkeypatch):
        """Drive a full send of a draft carrying no `sent_by` — the ordinary
        field-authored shape, since memo.draft never writes the field and
        memo.compose strips one. Returns (ledger row, delivery commit message).
        """
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        outbox = sender_repo / "state" / "memo-outbox"
        outbox.mkdir(parents=True)
        (outbox / "no-sentby-topic.md").write_text(
            "---\n"
            'title: "x"\n'
            'from: "agent-klabauter-engine"\n'
            'to: "example-retrieval-repo-em"\n'
            "created: 2026-08-25\n"
            "status: draft\n"
            "delivery_mode: receiver-repo\n"
            'summary: "s"\n'
            'kind: "fyi"\n'
            "---\n\nbody\n",
            encoding="utf-8", newline="\n",
        )
        _git(sender_repo, "add", "--", "state/memo-outbox/no-sentby-topic.md")
        _git(sender_repo, "commit", "-m", "stage draft no-sentby-topic")

        result = _memo_send({"dry_run": False, "topic": "no-sentby-topic"}, repo_root=sender_repo)

        assert result["exit_code"] == 0, result
        row = _read_sent_records(sender_repo)[0]
        delivery_msg = _git(
            receiver_repo, "log", "-1", "--format=%B", row["delivery_commit_sha"]
        ).stdout.decode("utf-8")
        return row, delivery_msg

    def test_sent_by_absent_on_draft_is_resolved_at_send_time(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A draft with no `sent_by` gets one resolved HERE, at send time.

        That is the whole point of the field: memo.draft never authors it and
        memo.compose strips it, so a send that does not resolve it ships every
        field-authored memo unrepliable. Regression for the 2026-08-25 rebuild,
        which delegated the duty upward to a caller that never existed.
        """
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "6f1e0c9a-1111-4222-8333-444455556666")
        row, _ = self._send_draft_without_sent_by(tmp_path, monkeypatch)
        assert row["sent_by"] == "6f1e0c9a-1111-4222-8333-444455556666"

    def test_delivery_commit_carries_a_session_id_trailer(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The delivery commit carries `Session-Id:` as a SECOND, independent
        carrier of sender identity.

        DoE's resolve-peer-address.py names a commit trailer as one of three
        inputs to the only sanctioned session-id -> peer-name join, and an
        inbound memo has no claim decision to consult instead. On 2026-08-25
        three memos whose frontmatter carrier had already failed still named
        their sender through this trailer alone.
        """
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "6f1e0c9a-1111-4222-8333-444455556666")
        _, delivery_msg = self._send_draft_without_sent_by(tmp_path, monkeypatch)
        # Its own final paragraph, or git's trailer parser does not see it.
        assert delivery_msg.rstrip("\n").endswith(
            "\n\nSession-Id: 6f1e0c9a-1111-4222-8333-444455556666"
        ), delivery_msg

    def test_delivery_commit_omits_the_trailer_when_unresolved(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """No trailer at all beats a `Session-Id: unresolved` one — a trailer
        exists to be joined to an address, and a sentinel value would be one
        every reader must learn to reject. The absence is recorded in the
        memo's `sent_by:` frontmatter, which is where it belongs."""
        for var in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
            monkeypatch.delenv(var, raising=False)
        _, delivery_msg = self._send_draft_without_sent_by(tmp_path, monkeypatch)
        assert "Session-Id" not in delivery_msg, delivery_msg

    def test_unresolved_sender_is_reported_on_the_envelope(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """An un-nameable sender is DELIVERED, and SAID.

        The sentinel is write-only otherwise -- it reaches the delivered
        memo and the ledger row, and nothing reads either back, which is how
        67 unattributed memos shipped over three days in 2026-08 before the
        receiving repo reported it. The envelope flag is what makes the next
        one cost a line at send time.
        """
        for var in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
            monkeypatch.delenv(var, raising=False)
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "unattributed-topic", sent_by="")

        result = _memo_send(
            {"dry_run": False, "topic": "unattributed-topic"}, repo_root=sender_repo
        )

        assert result["exit_code"] == 0, result
        assert result["acted"][0]["sender_unattributed"] is True

    def test_named_sender_is_not_flagged_unattributed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The flag is not always-on: a resolved sender clears it."""
        monkeypatch.setenv("COORDINATOR_SESSION_ID", "6f1e0c9a-1111-4222-8333-444455556666")
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "attributed-topic", sent_by="")

        result = _memo_send(
            {"dry_run": False, "topic": "attributed-topic"}, repo_root=sender_repo
        )

        assert result["exit_code"] == 0, result
        assert result["acted"][0]["sender_unattributed"] is False

    def test_sent_by_unresolvable_session_uses_the_sentinel(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The sentinel is the resolution-FAILURE case, never the ordinary one:
        an un-nameable sender says so in the field, is never silently omitted,
        and never fails the delivery."""
        for var in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
            monkeypatch.delenv(var, raising=False)
        row, _ = self._send_draft_without_sent_by(tmp_path, monkeypatch)
        assert row["sent_by"] == "unresolved"


# ---------------------------------------------------------------------------
# AC3: receiver-side commit runs no hook, exactly one spawn
# ---------------------------------------------------------------------------

_CANARY_HOOKS = ("pre-commit", "post-commit", "pre-push")


def _install_hook_canary(repo: Path) -> Path:
    witness_dir = repo.parent / "hook-witness"
    witness_dir.mkdir(exist_ok=True)
    hooks_dir = repo / ".git" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    for hook in _CANARY_HOOKS:
        script = hooks_dir / hook
        script.write_text(
            f'#!/bin/sh\ntouch "{witness_dir.as_posix()}/{hook}"\nexit 0\n',
            encoding="utf-8",
        )
        script.chmod(0o755)
    return witness_dir


class TestNoReceiverHooksFire:
    def test_failed_sender_receipt_carries_its_reason(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A failed sender-side receipt must carry the git stderr on the result.

        Regression, 2026-08-25. The pathspec cause fixed the same day
        (569e39e1b) was diagnosed only after TWO real sends failed identically,
        because the op logged the deciding stderr to a WARNING the engine does
        not retain and the CLI printed a generic line. The very next real send
        hit a DIFFERENT cause and the reason was again unavailable -- the
        diagnostic gap outlived the bug it hid.

        `sender_commit_stderr` is present ONLY on the failure path, so a
        successful send stays exactly as it was.
        """
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "receipt-fails", track=False)

        def _failing_commit_paths(worktree, *a, **kw):
            # Fail ONLY the sender-side receipt. The receiver-side delivery
            # commit goes through a different function entirely
            # (`commit_authored_new_file`), which is the ordering this op
            # guarantees, so this needs no worktree discrimination.
            # `commit_paths` signals failure by RAISING `CommitRefused`, not
            # by returning a falsy outcome, so the simulation raises.
            raise memo_send_module.CommitRefused("fatal: simulated receipt failure")

        monkeypatch.setattr(memo_send_module, "commit_paths", _failing_commit_paths)

        result = _memo_send(
            {"dry_run": False, "topic": "receipt-fails"}, repo_root=sender_repo
        )
        acted = result["acted"][0]

        assert acted["sender_committed"] is False, acted
        assert acted["sender_commit_stderr"] == "fatal: simulated receipt failure", (
            "a failed receipt must carry the deciding stderr out of the op -- "
            "without it the operator sees only the CLI's generic line and "
            "cannot tell which failure they hit"
        )

    def test_git_ignored_receipt_paths_are_not_a_failed_receipt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ignored sent/ + ledger paths have nothing to commit: no commit is
        forced, and the CLI's "recover: ..." line (keyed off sender_committed)
        stays silent."""
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        (sender_repo / ".gitignore").write_text(".coordinator-local/\n", encoding="utf-8")
        _write_draft(sender_repo, "ignored-receipt", track=False)

        result = _memo_send(
            {"dry_run": False, "topic": "ignored-receipt"}, repo_root=sender_repo
        )

        assert result["exit_code"] == 0, result
        acted = result["acted"][0]
        assert acted["sender_committed"] is True, acted
        assert "sender_commit_stderr" not in acted
        assert _git(sender_repo, "ls-files").stdout.decode("utf-8").split() == [".gitkeep"]
        assert len(_read_sent_records(sender_repo)) == 1

    def test_sender_receipt_lands_when_the_draft_was_never_committed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An UNTRACKED outbox draft must still produce a sender-side receipt.

        Regression, 2026-08-25. Every other test here stages the draft through
        `_write_draft`, which COMMITS it -- so the outbox path was always known
        to git and its deletion always stageable. The real canonical workflow
        does not do that: `cross-repo-memo draft <topic>` leaves the draft
        untracked, and `send` follows immediately.

        In that case the op passed the outbox path to `commit_scoped` anyway,
        to stage the move's deletion leg. After the move the path is gone from
        disk AND unknown to git, so git failed the WHOLE commit with
        "pathspec ... did not match any file(s) known to git": the delivery
        landed in the receiver's tree, and the sender's sent/ copy and ledger
        row were left staged-but-uncommitted. It fired on the first two real
        sends ever made through the rebuilt channel.

        The fixture's own comment asserted the opposite -- "a staged outbox
        draft is tracked at rest" -- which is why twenty passing tests never
        saw it. This test exists to keep that assumption from being re-encoded.
        """
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "untracked-topic", track=False)

        # Precondition: the draft really is unknown to git.
        tracked = _git(sender_repo, "ls-files", "--", "state/memo-outbox/untracked-topic.md")
        assert tracked.stdout.decode("utf-8").strip() == ""

        result = _memo_send(
            {"dry_run": False, "topic": "untracked-topic"}, repo_root=sender_repo
        )

        assert result["exit_code"] == 0, result
        acted = result["acted"][0]
        assert acted["committed"] is True
        assert acted["sender_committed"] is True, (
            "the sender-side receipt must land even though the draft was never "
            "committed -- this is the bug this test exists for"
        )

        # The receipt is COMMITTED, not merely staged -- and HEAD is the proof,
        # not a clean tree. `commit_scoped` commits through a private index and
        # never refreshes the shared one (see the note in
        # `test_happy_path_three_writes`), so the committed paths still read as
        # staged-deleted afterwards. That is the design, not a failed commit.
        sent_path = sender_repo / ".coordinator-local" / "memo-outbox" / "sent" / "untracked-topic.md"
        assert sent_path.exists()
        _git(sender_repo, "cat-file", "-e", "HEAD:.coordinator-local/memo-outbox/sent/untracked-topic.md")
        _git(sender_repo, "cat-file", "-e", f"HEAD:{result['acted'][0]['sent_record']}")
        assert not (sender_repo / "state" / "memo-outbox" / "untracked-topic.md").exists()

    def test_sender_deleted_is_never_a_head_absent_member(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """P027-T5 census: `sender_deleted`'s derivation
        (`memo_send.py`'s `[outbox_relpath] if draft_removed and
        git_native._head_entry_for(...) is not None else []`) can only ever
        name the outbox path when HEAD already carries it -- so it cannot
        itself hand `commit_paths` a HEAD-absent `deleted_paths` member.
        Proven by spying on the sender-side `commit_paths` call for an
        UNTRACKED draft (never committed, so `_head_entry_for` answers
        None): `deleted_paths` must come back empty, never naming the
        outbox path."""
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "census-topic", track=False)

        seen: dict = {}
        real_commit_paths = memo_send_module.commit_paths

        def _spy(root, paths, message, *, deleted_paths=(), **kwargs):
            if any(str(p).endswith("census-topic.md") for p in (paths or ())):
                seen["deleted_paths"] = list(deleted_paths)
            return real_commit_paths(
                root, paths, message, deleted_paths=deleted_paths, **kwargs
            )

        monkeypatch.setattr(memo_send_module, "commit_paths", _spy)

        result = _memo_send(
            {"dry_run": False, "topic": "census-topic"}, repo_root=sender_repo
        )

        assert result["exit_code"] == 0, result
        assert seen.get("deleted_paths") == []

    def test_receiver_side_hooks_never_fire(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        witness = _install_hook_canary(receiver_repo)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "no-hooks-topic")

        result = _memo_send({"dry_run": False, "topic": "no-hooks-topic"}, repo_root=sender_repo)

        assert result["exit_code"] == 0, result
        fired = sorted(p.name for p in witness.iterdir())
        assert fired == [], f"receiver hooks fired: {fired}"


# ---------------------------------------------------------------------------
# AC4: fail loud, never fall back to a spawning commit
# ---------------------------------------------------------------------------

class TestReceiverCommitDeclineFailsLoud:
    def test_declined_commit_fails_loud_no_sender_receipt(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "declined-topic")

        def _fake_decline(*args, **kwargs):
            return git_native.GitResult(returncode=1, stdout="", stderr="synthetic decline")

        monkeypatch.setattr(git_native, "build_new_file_commit", _fake_decline)
        monkeypatch.setattr(git_native, "commit_authored_new_file", _fake_decline)

        result = _memo_send({"dry_run": False, "topic": "declined-topic"}, repo_root=sender_repo)

        assert result["exit_code"] != 0
        assert result["acted"] == []
        assert len(result["failed"]) == 1
        assert "synthetic decline" in result["failed"][0]["reason"]
        assert "AC4" in result["failed"][0]["reason"]
        # Nothing receiver-side or sender-side is left behind: no checkout
        # write, no owed push, no receipt.
        assert not list((receiver_repo / "cross-repo" / "inbox").glob("*.md"))
        assert _git(receiver_repo, "status", "--porcelain").stdout.decode("utf-8").strip() == ""
        assert _pending_records(sender_repo) == []
        assert (sender_repo / "state" / "memo-outbox" / "declined-topic.md").exists()
        assert not (sender_repo / ".coordinator-local" / "memo-outbox" / "sent").exists()
        assert _read_sent_records(sender_repo) == []

    def test_retry_after_declined_commit_is_not_blocked_by_no_clobber(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A declined delivery leaves nothing that makes the identical re-run a
        collision: the retry reaches the commit leg again and lands."""
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "retry-topic")

        def _fake_decline(*args, **kwargs):
            return git_native.GitResult(returncode=1, stdout="", stderr="synthetic decline")

        with monkeypatch.context() as patched:
            patched.setattr(git_native, "build_new_file_commit", _fake_decline)
            patched.setattr(git_native, "commit_authored_new_file", _fake_decline)
            first = _memo_send({"dry_run": False, "topic": "retry-topic"}, repo_root=sender_repo)
        assert first["exit_code"] != 0

        second = _memo_send({"dry_run": False, "topic": "retry-topic"}, repo_root=sender_repo)
        assert second["exit_code"] == 0, second
        assert len(_pending_records(sender_repo)) == 1


# ---------------------------------------------------------------------------
# C3 (docs/plans/2026-09-11-memo-send-returns-ok-with-a-commit-sha-t.md):
# the receipt asserts a VERIFIED commit, never a merely-returned one. The
# incident's exact shape: `commit_authored_new_file` reports ok=True and a
# sha, but that sha names no object in the receiver's own store.
# ---------------------------------------------------------------------------

_UNVERIFIABLE_SHA = "deadbeef" * 5  # 40 hex chars, never written anywhere


def _fake_ok_but_unverifiable_commit(*args, **kwargs):
    """Simulates the incident: `commit_authored_new_file` reports success
    while naming a sha that is not a real object in the receiver's repo —
    e.g. a ref that got reset/force-updated between the write and this
    return, per this plan's leading (unestablished) C1 hypothesis."""
    return git_native.GitResult(returncode=0, stdout=_UNVERIFIABLE_SHA, stderr="")


class TestUnverifiedDeliveryCommitFailsLoud:
    def test_unverified_commit_sha_leaves_nothing_half_done(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "unverifiable-topic")

        monkeypatch.setattr(git_native, "build_new_file_commit", _fake_ok_but_unverifiable_commit)
        monkeypatch.setattr(git_native, "commit_authored_new_file", _fake_ok_but_unverifiable_commit)

        result = _memo_send(
            {"dry_run": False, "topic": "unverifiable-topic"}, repo_root=sender_repo
        )

        assert result["exit_code"] != 0, result
        assert result["acted"] == []
        assert len(result["failed"]) == 1

        # Half 1: no sent-copy written in the sender's outbox sent/.
        assert not (
            sender_repo / ".coordinator-local" / "memo-outbox" / "sent" / "unverifiable-topic.md"
        ).exists()

        # Half 2: no sent record written.
        assert _read_sent_records(sender_repo) == []

        # Half 3: nothing owes a push and nothing is anchored; the receiver's
        # tree was never written.
        assert _pending_records(sender_repo) == []
        assert anchor_names(resolve_git_common_dir(receiver_repo)) == []
        status = _git(receiver_repo, "status", "--porcelain")
        assert status.stdout.decode("utf-8").strip() == ""

        # Half 4: a refusal the caller can act on, naming the sha.
        reason = result["failed"][0]["reason"]
        assert _UNVERIFIABLE_SHA in reason, reason
        assert "not sent" in reason, reason

        # The original draft is still there, unsent — a re-run is not blocked.
        assert (sender_repo / "state" / "memo-outbox" / "unverifiable-topic.md").exists()


# ---------------------------------------------------------------------------
# AC6: collision refused on both legs, independently
# ---------------------------------------------------------------------------

class TestCollisionRefused:
    def test_precheck_refuses_existing_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "collision-topic")

        # Compute the exact target filename the same way the handler does,
        # then pre-seed a collision at it.
        from coordinator_core.ops.fleet._memo_compose import _memo_filename
        import datetime as _dt
        filename = _memo_filename(_dt.date.today().isoformat(), "agent-klabauter-engine", "collision-topic")
        target = receiver_repo / "cross-repo" / "inbox" / filename
        target.write_text("already here\n", encoding="utf-8")
        _git(receiver_repo, "add", "-A")
        _git(receiver_repo, "commit", "-q", "-m", "prior delivery")
        _git(receiver_repo, "push", "-q", "origin", "work/test/2026-11-16")

        result = _memo_send({"dry_run": False, "topic": "collision-topic"}, repo_root=sender_repo)

        assert result["exit_code"] != 0
        assert result["acted"] == []
        assert len(result["failed"]) == 1
        assert "collision" in result["failed"][0]["reason"]
        assert target.read_text(encoding="utf-8") == "already here\n"
        assert _pending_records(sender_repo) == []

    def test_a_worktree_only_file_is_not_a_collision(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Only the upstream base tree decides a collision: an untracked copy in
        the receiver's checkout neither blocks the delivery nor is touched."""
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "worktree-only-topic")
        from coordinator_core.ops.fleet._memo_compose import _memo_filename
        import datetime as _dt
        filename = _memo_filename(_dt.date.today().isoformat(), "agent-klabauter-engine", "worktree-only-topic")
        target = receiver_repo / "cross-repo" / "inbox" / filename
        target.write_text("local scratch\n", encoding="utf-8")

        result = _memo_send({"dry_run": False, "topic": "worktree-only-topic"}, repo_root=sender_repo)

        assert result["exit_code"] == 0, result
        assert target.read_text(encoding="utf-8") == "local scratch\n"

    def test_the_delivery_refuses_a_collision_the_precheck_misses(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The base-tree check inside the delivery is the second, independent
        leg: with the pre-check blinded, a path already upstream is still refused."""
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "race-topic")

        from coordinator_core.ops.fleet._memo_compose import _memo_filename
        import datetime as _dt
        filename = _memo_filename(_dt.date.today().isoformat(), "agent-klabauter-engine", "race-topic")
        target = receiver_repo / "cross-repo" / "inbox" / filename
        target.write_text("raced in\n", encoding="utf-8")
        _git(receiver_repo, "add", "-A")
        _git(receiver_repo, "commit", "-q", "-m", "raced in")
        _git(receiver_repo, "push", "-q", "origin", "work/test/2026-11-16")
        monkeypatch.setattr(memo_send_module, "_base_tree_has", lambda *a, **k: False)

        result = _memo_send({"dry_run": False, "topic": "race-topic"}, repo_root=sender_repo)

        assert result["exit_code"] != 0
        assert result["acted"] == []
        assert len(result["failed"]) == 1
        assert "collision" in result["failed"][0]["reason"]
        assert target.read_text(encoding="utf-8") == "raced in\n"
        assert _pending_records(sender_repo) == []


# ---------------------------------------------------------------------------
# C4 (docs/plans/2026-09-11-memo-deliveries-survive-the-receiver-s-o.md):
# memo.send anchors every delivery; the receipt records it.
# ---------------------------------------------------------------------------

class TestDeliveryIsAnchored:
    def test_successful_send_creates_the_ref_pointing_at_the_delivered_bytes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "anchor-happy-topic")

        result = _memo_send(
            {"dry_run": False, "topic": "anchor-happy-topic"}, repo_root=sender_repo
        )

        assert result["exit_code"] == 0, result
        acted = result["acted"][0]
        assert acted["anchored"] is True
        assert "anchor_warning" not in acted

        delivery_commit_sha = acted["delivery_commit_sha"]

        common_dir = resolve_git_common_dir(receiver_repo)
        triples = [t for t in anchor_names(common_dir) if t[1] == delivery_commit_sha]
        assert len(triples) == 1, anchor_names(common_dir)
        blob_sha = triples[0][2]
        shown = _git(
            receiver_repo, "show", f"{delivery_commit_sha}:cross-repo/inbox/{triples[0][0]}"
        ).stdout
        assert resolve_anchor(common_dir, blob_sha) == shown

    def test_ledger_row_carries_anchor_ref(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "anchor-ledger-topic")

        result = _memo_send(
            {"dry_run": False, "topic": "anchor-ledger-topic"}, repo_root=sender_repo
        )
        assert result["exit_code"] == 0, result
        delivery_commit_sha = result["acted"][0]["delivery_commit_sha"]

        filename = anchor_names(resolve_git_common_dir(receiver_repo))[0][0]

        rows = _read_sent_records(sender_repo)
        assert rows[0]["anchor_ref"] == ANCHOR_REF_PREFIX + filename + "/" + delivery_commit_sha

    def test_lost_anchor_cas_after_the_branch_landing_still_reports_delivered_with_a_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pre-create the anchor's own lock file so `write_anchor`'s CAS
        loses for real (`cas_ref`'s `O_CREAT|O_EXCL` on `<ref>.lock` refuses
        outright against an existing lock) -- simulating a peer holding it.
        The receiver's HEAD branch already carries the commit, so the memo is
        delivered: ok, an anchor warning, no push-pending record and no
        anchor (the sweep pushes the branch's own history)."""
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "anchor-lost-topic")

        def _lock_after(real):
            def _wrapped(rel_path, content, msg_file, repo_path, **kwargs):
                result = real(rel_path, content, msg_file, repo_path, **kwargs)
                if result.ok:
                    sha = result.stdout.strip()
                    filename = Path(rel_path).name
                    common_dir = resolve_git_common_dir(repo_path)
                    lock_path = common_dir / (
                        ANCHOR_REF_PREFIX + filename + "/" + sha + ".lock"
                    )
                    lock_path.parent.mkdir(parents=True, exist_ok=True)
                    lock_path.write_bytes(b"held by a peer\n")
                return result
            return _wrapped

        for name in ("build_new_file_commit", "commit_authored_new_file"):
            monkeypatch.setattr(git_native, name, _lock_after(getattr(git_native, name)))

        result = _memo_send(
            {"dry_run": False, "topic": "anchor-lost-topic"}, repo_root=sender_repo
        )

        assert result["exit_code"] == 0, result
        assert result["failed"] == []
        item = result["acted"][0]
        assert item["delivery_outcome"] == "delivered"
        assert item["anchored"] is False
        assert item["anchor_warning"]
        assert "push_pending_record" not in item
        sha = item["delivery_commit_sha"]
        assert _git(receiver_repo, "rev-parse", "HEAD").stdout.decode().strip() == sha
        assert _pending_records(sender_repo) == []
        assert _read_sent_records(sender_repo)[0]["anchor_ref"] is None

    def test_lost_cas_where_the_ref_already_matches_reports_anchored_true_no_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """eng-director F7. A CAS loss whose ref already equals the
        intended blob (a peer anchored the SAME delivery -- identical
        filename, commit sha, and bytes -- immediately before this call's
        own CAS attempt) must not warn `anchored: false` for an anchor that
        already exists correctly.
        """
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "anchor-race-topic")

        real_build = git_native.build_new_file_commit

        def _commit_then_preanchor_and_force_a_loss(rel_path, content, msg_file, repo_path, **kwargs):
            result = real_build(rel_path, content, msg_file, repo_path, **kwargs)
            if result.ok:
                sha = result.stdout.strip()
                filename = Path(rel_path).name
                common_dir = resolve_git_common_dir(repo_path)
                # A peer anchors this exact delivery first -- same filename,
                # commit sha, and bytes memo.send's own write below will use.
                peer_sha = write_anchor(common_dir, filename, sha, content.encode("utf-8"))
                assert peer_sha is not None
                # Now force THIS call's own CAS to report a loss even though
                # the ref is already correct.
                real_cas = anchor_module.cas_ref
                monkeypatch.setattr(
                    anchor_module, "cas_ref",
                    lambda gitdir, ref, *a, **k: (
                        real_cas(gitdir, ref, *a, **k)
                        if ref.startswith(anchor_module.PIN_REF_PREFIX) else False
                    ),
                )
            return result

        monkeypatch.setattr(git_native, "build_new_file_commit", _commit_then_preanchor_and_force_a_loss)

        result = _memo_send(
            {"dry_run": False, "topic": "anchor-race-topic"}, repo_root=sender_repo
        )

        assert result["exit_code"] == 0, result
        acted = result["acted"][0]
        assert acted["anchored"] is True
        assert "anchor_warning" not in acted

    def test_declined_commit_writes_no_anchor(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "anchor-declined-topic")

        def _fake_decline(*args, **kwargs):
            return git_native.GitResult(returncode=1, stdout="", stderr="synthetic decline")

        monkeypatch.setattr(git_native, "build_new_file_commit", _fake_decline)
        monkeypatch.setattr(git_native, "commit_authored_new_file", _fake_decline)

        result = _memo_send(
            {"dry_run": False, "topic": "anchor-declined-topic"}, repo_root=sender_repo
        )
        assert result["exit_code"] != 0

        common_dir = resolve_git_common_dir(receiver_repo)
        assert anchor_names(common_dir) == []

    def test_unverified_commit_sha_writes_no_anchor(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "anchor-unverified-topic")

        monkeypatch.setattr(git_native, "build_new_file_commit", _fake_ok_but_unverifiable_commit)
        monkeypatch.setattr(git_native, "commit_authored_new_file", _fake_ok_but_unverifiable_commit)

        result = _memo_send(
            {"dry_run": False, "topic": "anchor-unverified-topic"}, repo_root=sender_repo
        )
        assert result["exit_code"] != 0

        common_dir = resolve_git_common_dir(receiver_repo)
        assert anchor_names(common_dir) == []

    def test_send_path_from_the_anchor_write_onward_makes_zero_spawns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The anchor write (`_memo_anchor`, in-process per its own module
        docstring) and the sender-side receipt commit (`commit_paths`, zero
        spawns per this module's own docstring) must add no git spawn to the
        send path. `subprocess.run` is disabled from the moment the
        receiver-side commit returns, so any spawn from the receiver index
        write, the anchor write or the sender receipt raises loud instead of
        passing silently.
        """
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "anchor-no-spawn-topic")

        real_build = git_native.build_new_file_commit

        def _build_then_disable_spawns(rel_path, content, msg_file, repo_path, **kwargs):
            result = real_build(rel_path, content, msg_file, repo_path, **kwargs)

            def _forbidden(*a, **k):
                raise AssertionError(
                    "no git spawn is expected past the receiver-side commit "
                    "-- the anchor write and the sender receipt are both "
                    "documented zero-spawn"
                )

            monkeypatch.setattr(subprocess, "run", _forbidden)
            return result

        monkeypatch.setattr(git_native, "build_new_file_commit", _build_then_disable_spawns)

        result = _memo_send(
            {"dry_run": False, "topic": "anchor-no-spawn-topic"}, repo_root=sender_repo
        )

        assert result["exit_code"] == 0, result
        acted = result["acted"][0]
        assert acted["anchored"] is True
        assert acted["sender_committed"] is True


# ---------------------------------------------------------------------------
# The receiver's HEAD, index and worktree are never written by a delivery
# ---------------------------------------------------------------------------

def _receiver_status(receiver_repo: Path) -> str:
    return _git(receiver_repo, "status", "--porcelain").stdout.decode("utf-8")


def _receiver_checkout_state(receiver_repo: Path) -> tuple:
    return (
        _git(receiver_repo, "rev-parse", "HEAD").stdout,
        _git(receiver_repo, "symbolic-ref", "HEAD").stdout,
        (receiver_repo / ".git" / "index").read_bytes(),
    )


class TestReceiverCheckoutIsNeverWritten:
    """A delivery behind the tracking tip is an object-only commit on it plus one hook-free commit of the
    memo on the receiver's HEAD branch; dirty files and the HEAD branch name stay as they were."""

    def _send(self, tmp_path, monkeypatch, topic, *, prepare=None, env=None):
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, topic)
        if prepare is not None:
            prepare(receiver_repo)
        for key, value in (env or {}).items():
            monkeypatch.setenv(key, value)
        result = _memo_send({"dry_run": False, "topic": topic}, repo_root=sender_repo)
        for key in (env or {}):
            monkeypatch.delenv(key)
        return result, receiver_repo

    def test_receiver_status_is_clean_after_a_send(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        result, receiver_repo = self._send(tmp_path, monkeypatch, "index-clean-topic")

        assert result["exit_code"] == 0, result
        assert "receiver_index_warning" not in result["acted"][0]
        assert _receiver_status(receiver_repo) == ""

    def test_an_inherited_git_index_file_does_not_redirect_anything(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Inside a git hook `GIT_INDEX_FILE` names the CALLER's index; no index
        is created or written for it."""
        foreign_index = tmp_path / "foreign.index"
        result, receiver_repo = self._send(
            tmp_path, monkeypatch, "inherited-index-topic",
            env={"GIT_INDEX_FILE": str(foreign_index)},
        )

        assert result["exit_code"] == 0, result
        assert _receiver_status(receiver_repo) == ""
        assert not foreign_index.exists()

    def test_an_unspliceable_index_is_irrelevant(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A v4 index is refused by the in-process writer; the delivery never
        refuses a splice of it, so the send still lands on the branch and the index stays
        byte-identical (no spawn fallback)."""
        before: dict = {}

        def _prepare(repo: Path) -> None:
            _git(repo, "update-index", "--index-version", "4")
            before["index"] = (repo / ".git" / "index").read_bytes()

        result, receiver_repo = self._send(
            tmp_path, monkeypatch, "v4-index-topic", prepare=_prepare,
        )

        assert result["exit_code"] == 0, result
        assert result["acted"][0]["delivery_outcome"] == "delivered"
        assert (receiver_repo / ".git" / "index").read_bytes() == before["index"]

    def test_a_held_index_lock_neither_blocks_nor_is_stolen(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A peer mid-write on `index.lock` (non-empty, fresh) does not block the
        delivery, and the lock is left in place."""
        def _hold_lock(repo: Path) -> None:
            (repo / ".git" / "index.lock").write_bytes(b"DIRC peer is mid-write")

        result, receiver_repo = self._send(
            tmp_path, monkeypatch, "held-lock-topic", prepare=_hold_lock
        )

        assert result["exit_code"] == 0, result
        acted = result["acted"][0]
        assert acted["committed"] is True
        assert "receiver_index_warning" not in acted
        assert (receiver_repo / ".git" / "index.lock").exists()

    def test_a_dirty_tree_on_a_branch_behind_upstream_is_untouched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The R1 shape: the receiver's local branch is behind upstream and its
        tree is dirty. The delivery parents on the upstream tip and every
        checkout fact stays byte-identical."""
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "behind-topic")
        from coordinator_core import daily_day, machine_resolver

        day = f"work/{machine_resolver.compute_machine()}/{daily_day.local_day(str(receiver_repo))}"
        _git(receiver_repo, "checkout", "-q", "-b", day)
        _git(receiver_repo, "push", "-q", "-u", "origin", day)
        bare = tmp_path / "receiver-repo-origin.git"
        peer = tmp_path / "peer-clone"
        _git(tmp_path, "clone", "-q", "-b", day, str(bare), str(peer))
        _git(peer, "config", "user.email", "peer@agent-klabauter.test")
        _git(peer, "config", "user.name", "Peer")
        (peer / "upstream-only.txt").write_text("upstream\n", encoding="utf-8")
        _git(peer, "add", "-A")
        _git(peer, "commit", "-q", "-m", "upstream moves on")
        _git(peer, "push", "-q", "origin", day)
        _git(receiver_repo, "fetch", "-q", "origin")
        (receiver_repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        (receiver_repo / "cross-repo" / "inbox" / ".gitkeep").write_text("x\n", encoding="utf-8")
        before = _receiver_checkout_state(receiver_repo)
        status_before = _receiver_status(receiver_repo)
        branch_before = _git(receiver_repo, "rev-parse", f"refs/heads/{day}").stdout
        tip = _git(receiver_repo, "rev-parse", f"refs/remotes/origin/{day}").stdout
        assert tip != branch_before

        result = _memo_send({"dry_run": False, "topic": "behind-topic"}, repo_root=sender_repo)

        assert result["exit_code"] == 0, result
        sha = result["acted"][0]["delivery_commit_sha"]
        assert _git(receiver_repo, "rev-parse", f"{sha}^").stdout == tip
        after = _receiver_checkout_state(receiver_repo)
        assert after[1] == before[1]
        assert _git(receiver_repo, "rev-parse", "HEAD^").stdout == before[0]
        assert _git(receiver_repo, "rev-parse", f"refs/heads/{day}^").stdout == branch_before
        assert len(list((receiver_repo / "cross-repo" / "inbox").glob("*behind-topic.md"))) == 1
        assert _receiver_status(receiver_repo) == status_before
        assert (receiver_repo / "dirty.txt").read_text(encoding="utf-8") == "dirty\n"
        assert [r["commit_sha"] for r in _pending_records(sender_repo)] == [sha]


# ---------------------------------------------------------------------------
# AC8: reachable through the door
# ---------------------------------------------------------------------------

class TestRegistration:
    def test_registered_in_registry_map(self) -> None:
        from coordinator_core.ops._registry_map import OP_MODULE_MAP
        assert OP_MODULE_MAP["memo.send"] == "coordinator_core.ops.fleet.memo_send"

    def test_registered_in_ipc_registry_after_import(self) -> None:
        import coordinator_core.ops.fleet.memo_send  # noqa: F401
        from coordinator_core.ipc import _REGISTRY
        assert "memo.send" in _REGISTRY
        assert _REGISTRY["memo.send"] is memo_send_module._memo_send

    def test_mutates_declaration_matches_deleted_originals_contract(self) -> None:
        """The per-send record is a globbed write in `MUTATES`; no append-only
        file is declared."""
        assert not hasattr(memo_send_module, "MUTATES_APPEND")
        assert memo_send_module.MUTATES == [
            ".coordinator-local/memo-outbox/sent-records/*/*.json",
            "state/memo-outbox/*.md",
            "cross-repo/inbox/*.md",
            "state/cross-repo/inbox/*.md",
        ]


# ---------------------------------------------------------------------------
# Each send writes one write-once record; no shared ledger file exists
# ---------------------------------------------------------------------------

class TestSendWritesOneSentRecord:
    def _sender_and_receiver(self, tmp_path, monkeypatch, topic) -> Path:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, topic)
        return sender_repo

    def test_send_leaves_no_ledger_and_one_record_named_in_the_commit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sender_repo = self._sender_and_receiver(tmp_path, monkeypatch, "record-topic")

        result = _memo_send({"dry_run": False, "topic": "record-topic"}, repo_root=sender_repo)

        assert result["exit_code"] == 0, result
        outbox = sender_repo / ".coordinator-local" / "memo-outbox"
        assert not (outbox / "sent-ledger.jsonl").exists()
        records = list((outbox / "sent-records").glob("*/*.json"))
        assert len(records) == 1
        acted = result["acted"][0]
        record_rel = records[0].relative_to(sender_repo).as_posix()
        assert acted["sent_record"] == record_rel

        row = json.loads(records[0].read_text(encoding="utf-8"))
        assert row["topic"] == "record-topic"
        assert row["to"] == "example-retrieval-repo-em"
        assert row["delivery_commit_sha"] == acted["delivery_commit_sha"]
        assert set(row) == set(memo_send_module._ledger_row(
            topic="t", to="x", kind="fyi", summary="s", delivered_to="d",
            in_reply_to=None, delivery_commit_sha="a" * 40, sent_by="b",
        ))

        stat = _git(sender_repo, "show", "--stat", "--format=", "HEAD").stdout.decode("utf-8")
        assert records[0].name in stat, stat
        assert "record-topic.md" in stat, stat

    def test_two_sends_write_two_records_and_never_rewrite_the_first(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sender_repo = self._sender_and_receiver(tmp_path, monkeypatch, "first-topic")
        _memo_send({"dry_run": False, "topic": "first-topic"}, repo_root=sender_repo)
        records_dir = sender_repo / ".coordinator-local" / "memo-outbox" / "sent-records"
        first = list(records_dir.glob("*/*.json"))
        assert len(first) == 1
        first_bytes = first[0].read_bytes()

        _write_draft(sender_repo, "second-topic")
        result = _memo_send({"dry_run": False, "topic": "second-topic"}, repo_root=sender_repo)

        assert result["exit_code"] == 0, result
        assert len(list(records_dir.glob("*/*.json"))) == 2
        assert first[0].read_bytes() == first_bytes

    def test_record_write_failure_reports_partial_failure_without_committing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from coordinator_core.ops.fleet import memo_sent_records

        sender_repo = self._sender_and_receiver(tmp_path, monkeypatch, "boom-topic")
        head_before = _git(sender_repo, "rev-parse", "HEAD").stdout

        def _boom(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(memo_sent_records, "write_record", _boom)
        result = _memo_send({"dry_run": False, "topic": "boom-topic"}, repo_root=sender_repo)

        assert result["exit_code"] != 0, result
        assert "sent record write failed" in result["failed"][0]["reason"]
        assert _git(sender_repo, "rev-parse", "HEAD").stdout == head_before


class TestIndexLockOnReceiptIsNotAFailedSend:
    """A peer holding `.git/index.lock` must not turn a DELIVERED memo into an
    internal error (2026-09-01).

    `commit_paths` raises `IndexWriteLockBusy` when a peer holds the index --
    routine, not exotic, at the ~50-session load norm this repo sizes for. It
    was absent from the sender-receipt `except` tuple, so it escaped `_memo_send`
    entirely and surfaced at the JSON-RPC boundary as a bare
    `-32603 Internal error: IndexWriteLockBusy`.

    By that line the receiver commit, the delivered file and the ledger row have
    all landed. So the caller reads total failure for a send that fully
    succeeded, and the honest response to an internal error -- retry -- DOUBLE
    DELIVERS. Example-retrieval-repo-em reported exactly this shape.

    The module's ordering guarantee already names the correct outcome: "an
    uncredited delivery is merely untidy". This asserts the op reports it that
    way instead of raising.
    """

    def test_index_lock_busy_reports_uncommitted_receipt_not_an_exception(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from coordinator_core.git.index_write import IndexWriteLockBusy

        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "peer-holds-index", track=False)

        def _locked_commit_paths(worktree, *a, **kw):
            raise IndexWriteLockBusy(
                f"{worktree}/.git/index.lock exists -- a peer holds the index"
            )

        monkeypatch.setattr(memo_send_module, "commit_paths", _locked_commit_paths)

        # The contract under test is "returns an envelope", so an escaping
        # exception fails the test by propagating -- no pytest.raises here.
        result = _memo_send(
            {"dry_run": False, "topic": "peer-holds-index"}, repo_root=sender_repo
        )

        acted = result["acted"][0]
        assert acted["written"] is True
        assert acted["committed"] is True, (
            "the DELIVERY landed -- that is what makes a retry a double-delivery"
        )
        assert acted["sender_committed"] is False
        assert "index.lock" in acted["sender_commit_stderr"], (
            "the deciding reason must reach the caller, not the engine's log"
        )
        assert result["failed"] == [], "a delivered memo is not a failed item"

    def test_delivered_memo_is_actually_on_disk_in_the_receiver_inbox(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The claim above rests on the delivery having really landed, so it is
        asserted against the receiver's object store rather than the envelope
        alone: the memo is in the anchored delivery commit's tree."""
        from coordinator_core.git.index_write import IndexWriteLockBusy

        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(sender_repo, "peer-holds-index-2", track=False)

        monkeypatch.setattr(
            memo_send_module,
            "commit_paths",
            lambda worktree, *a, **kw: (_ for _ in ()).throw(
                IndexWriteLockBusy("index.lock exists")
            ),
        )

        result = _memo_send(
            {"dry_run": False, "topic": "peer-holds-index-2"}, repo_root=sender_repo
        )

        sha = result["acted"][0]["delivery_commit_sha"]
        tree = _git(receiver_repo, "ls-tree", "--name-only", f"{sha}:cross-repo/inbox")
        assert any("peer-holds-index-2" in n for n in tree.stdout.decode("utf-8").split()), (
            "the memo must be in the delivery commit's inbox tree"
        )


# ---------------------------------------------------------------------------
# C5 — memo.check_deliveries: sender-side sweep over the sent-ledger
# ---------------------------------------------------------------------------

def _write_sent_records(sender_repo: Path, rows: list[dict]) -> list[Path]:
    """Write each row as a sent record, restamping `sent_at` to within the
    last hour (oldest first, one minute apart): `iter_view` only reads records
    inside its age bound, so a fixed past date would be invisible to readers."""
    from coordinator_core.ops.fleet import memo_sent_records

    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    paths = []
    for i, row in enumerate(rows):
        when = now - datetime.timedelta(minutes=len(rows) - i)
        paths.append(memo_sent_records.write_record(
            sender_repo, {**row, "sent_at": when.strftime("%Y-%m-%dT%H:%M:%SZ")},
        ))
    return paths


def _read_sent_records(sender_repo: Path) -> list[dict]:
    records = sorted(
        (
            sender_repo / ".coordinator-local" / "memo-outbox" / "sent-records"
        ).glob("*/*.json")
    )
    return [json.loads(p.read_text(encoding="utf-8")) for p in records]


def _receiver_head_sha(receiver_repo: Path) -> str:
    return _git(receiver_repo, "rev-parse", "HEAD").stdout.decode().strip()


class TestCheckDeliveriesParams:
    def test_known_param_keys_is_exactly_dry_run(self) -> None:
        assert _CHECK_DELIVERIES_KNOWN_PARAM_KEYS == frozenset({"dry_run"})

    def test_dry_run_must_be_bool(self) -> None:
        result = _memo_check_deliveries({"dry_run": "yes"}, repo_root=None)
        assert result["exit_code"] == 1

    def test_dry_run_false_is_setup_error(self, tmp_path: Path) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        result = _memo_check_deliveries({"dry_run": False}, repo_root=sender_repo)
        assert result["exit_code"] == 1

    def test_unknown_param_rejected(self) -> None:
        result = _memo_check_deliveries(
            {"dry_run": True, "topic": "nope"}, repo_root=None
        )
        assert result["exit_code"] == 1

    def test_no_repo_root_is_setup_error(self) -> None:
        result = _memo_check_deliveries({"dry_run": True}, repo_root=None)
        assert result["exit_code"] == 1


class TestCheckDeliveriesSweep:
    def test_empty_ledger_is_no_candidates(self, tmp_path: Path) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        result = _memo_check_deliveries({"dry_run": True}, repo_root=sender_repo)
        assert result["exit_code"] == 0
        assert result["candidates"] == []

    def test_separates_verified_from_gone(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """One row's commit is a real object in the receiver, one row's is not
        — the sweep must classify each independently, never collapsing them."""
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        real_sha = _receiver_head_sha(receiver_repo)
        gone_sha = "a" * 40

        _write_sent_records(sender_repo, [
            {
                "sent_at": "2026-09-09T13:00:00Z",
                "to": "example-retrieval-repo-em",
                "topic": "landed-one",
                "delivery_commit_sha": real_sha,
                "delivery_branch": "refs/heads/main",
            },
            {
                "sent_at": "2026-09-09T13:00:10Z",
                "to": "example-retrieval-repo-em",
                "topic": "lost-one",
                "delivery_commit_sha": gone_sha,
                "delivery_branch": "refs/heads/main",
            },
        ])

        from coordinator_core.benchmarks.process_time import in_process_time_ms

        outcome = {}

        def _sweep() -> None:
            outcome["result"] = _memo_check_deliveries({"dry_run": True}, repo_root=sender_repo)

        timing = in_process_time_ms(_sweep)
        result = outcome["result"]
        assert result["exit_code"] == 0
        by_topic = {c["topic"]: c for c in result["candidates"]}

        assert by_topic["landed-one"]["status"] == _VERDICT_VERIFIED
        assert by_topic["lost-one"]["status"] == _VERDICT_GONE
        assert gone_sha in by_topic["lost-one"]["note"]

        assert timing["process_time_ms"] < 500.0, (
            "brightline: the whole sweep must stay inside 500ms process time "
            "end-to-end"
        )

    def test_unregistered_receiver_is_not_checkable_not_gone(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A receiver absent from this machine's registry must never read as
        GONE — that would manufacture a false loss report for a peer nobody
        checked out here."""
        sender_repo = _make_sender_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        _write_sent_records(sender_repo, [{
            "sent_at": "2026-09-09T13:00:00Z",
            "to": "some-unregistered-em",
            "topic": "unreachable-peer",
            "delivery_commit_sha": "b" * 40,
            "delivery_branch": "refs/heads/main",
        }])

        result = _memo_check_deliveries({"dry_run": True}, repo_root=sender_repo)
        assert result["exit_code"] == 0
        candidate = result["candidates"][0]
        assert candidate["status"] == _VERDICT_NOT_CHECKABLE
        assert candidate["status"] != _VERDICT_GONE

    def test_missing_delivery_branch_is_unknown_never_a_mismatch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A row predating the delivery_branch field must not be misread as a
        branch mismatch — its verdict rests solely on object existence."""
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        real_sha = _receiver_head_sha(receiver_repo)
        _write_sent_records(sender_repo, [{
            "sent_at": "2026-09-09T13:00:00Z",
            "to": "example-retrieval-repo-em",
            "topic": "pre-branch-field",
            "delivery_commit_sha": real_sha,
            # no delivery_branch key at all — predates C4
        }])

        result = _memo_check_deliveries({"dry_run": True}, repo_root=sender_repo)
        candidate = result["candidates"][0]
        assert candidate["delivery_branch"] is None
        assert candidate["status"] == _VERDICT_VERIFIED

    def test_malformed_record_is_skipped_not_fatal(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        shard = (
            sender_repo / ".coordinator-local" / "memo-outbox" / "sent-records"
            / datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m")
        )
        shard.mkdir(parents=True)
        (shard / f"{stamp}-broken-unattrib.json").write_text(
            "not json at all\n\n", encoding="utf-8"
        )

        result = _memo_check_deliveries({"dry_run": True}, repo_root=sender_repo)
        assert result["exit_code"] == 0
        assert result["candidates"] == []


# ---------------------------------------------------------------------------
# C7 — memo.check_deliveries: delivered means present or anchored, not the
# object exists. Verdicts widen from verified/gone/not_checkable to also
# carry `restorable`, and `verified` now covers three distinct reasons
# (present, disposed-of, pre-A2 fallback) — each test below names which.
# ---------------------------------------------------------------------------

class TestCheckDeliveriesPresenceAndAnchor:
    def test_present_in_inbox_is_verified_even_if_commit_object_is_gone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Presence in the receiver's own tree is the FIRST question — a row
        whose commit object is long gone still reads verified when the
        memo itself is sitting right there in inbox/."""
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        filename = "2026-09-11-someone-present-in-inbox.md"
        (receiver_repo / "cross-repo" / "inbox" / filename).write_text(
            "memo\n", encoding="utf-8",
        )
        gone_sha = "e" * 40

        _write_sent_records(sender_repo, [{
            "sent_at": "2026-09-09T13:00:00Z",
            "to": "example-retrieval-repo-em",
            "topic": "present-in-inbox",
            "delivery_commit_sha": gone_sha,
            "delivered_to": f"cross-repo/inbox/{filename}",
        }])

        result = _memo_check_deliveries({"dry_run": True}, repo_root=sender_repo)
        candidate = result["candidates"][0]
        assert candidate["status"] == _VERDICT_VERIFIED
        assert candidate["note"] is None

    def test_present_in_archive_is_verified(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The corpus is inbox OR archive — a memo the receiver has since
        filed away is still delivered, not lost."""
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        filename = "2026-09-11-someone-present-in-archive.md"
        archive_dir = receiver_repo / "cross-repo" / "archive"
        archive_dir.mkdir(parents=True)
        (archive_dir / filename).write_text("memo\n", encoding="utf-8")
        gone_sha = "f" * 40

        _write_sent_records(sender_repo, [{
            "sent_at": "2026-09-09T13:00:00Z",
            "to": "example-retrieval-repo-em",
            "topic": "present-in-archive",
            "delivery_commit_sha": gone_sha,
            "delivered_to": f"cross-repo/inbox/{filename}",
        }])

        result = _memo_check_deliveries({"dry_run": True}, repo_root=sender_repo)
        candidate = result["candidates"][0]
        assert candidate["status"] == _VERDICT_VERIFIED

    def test_absent_but_anchored_is_restorable(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Absent from the tree, but the anchor for this exact (filename,
        commit) still resolves -- the receiver's next workday-start
        restores it, so this is restorable, not gone."""
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        filename = "2026-09-11-someone-restorable.md"
        sha = "1" * 40
        common_dir = resolve_git_common_dir(receiver_repo)
        blob_sha = write_anchor(common_dir, filename, sha, b"memo bytes")
        assert blob_sha is not None

        _write_sent_records(sender_repo, [{
            "sent_at": "2026-09-09T13:00:00Z",
            "to": "example-retrieval-repo-em",
            "topic": "restorable-one",
            "delivery_commit_sha": sha,
            "delivered_to": f"cross-repo/inbox/{filename}",
            "anchor_ref": ANCHOR_REF_PREFIX + filename + "/" + sha,
        }])

        result = _memo_check_deliveries({"dry_run": True}, repo_root=sender_repo)
        candidate = result["candidates"][0]
        assert candidate["status"] == _VERDICT_RESTORABLE
        assert "workday-start" in candidate["note"]

    def test_absent_no_anchor_but_row_carries_anchor_ref_is_verified_disposed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Absent from the tree, the live anchor is gone too, but the row
        DID record an anchor_ref -- the receiver's own heal only retires an
        anchor after observing an archive or deliberate removal, so this
        reads as disposed of on purpose, not lost."""
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        filename = "2026-09-11-someone-disposed-of.md"
        sha = "2" * 40
        # No write_anchor call -- the anchor was retired (or never written
        # under this exact ref), only the ROW remembers it existed.

        _write_sent_records(sender_repo, [{
            "sent_at": "2026-09-09T13:00:00Z",
            "to": "example-retrieval-repo-em",
            "topic": "disposed-one",
            "delivery_commit_sha": sha,
            "delivered_to": f"cross-repo/inbox/{filename}",
            "anchor_ref": ANCHOR_REF_PREFIX + filename + "/" + sha,
        }])

        result = _memo_check_deliveries({"dry_run": True}, repo_root=sender_repo)
        candidate = result["candidates"][0]
        assert candidate["status"] == _VERDICT_VERIFIED
        assert "disposed" in candidate["note"]

    def test_absent_no_anchor_no_anchor_ref_falls_back_to_object_existence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A row predating anchors (no anchor_ref ever recorded) with a
        live commit object is the documented pre-A2 trap case -- verified,
        same outcome the old rule gave, now for the recorded reason."""
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        real_sha = _receiver_head_sha(receiver_repo)
        filename = "2026-09-11-someone-pre-a2.md"

        _write_sent_records(sender_repo, [{
            "sent_at": "2026-09-09T13:00:00Z",
            "to": "example-retrieval-repo-em",
            "topic": "pre-a2-fallback",
            "delivery_commit_sha": real_sha,
            "delivered_to": f"cross-repo/inbox/{filename}",
            # no anchor_ref key at all -- pre-A2 row
        }])

        result = _memo_check_deliveries({"dry_run": True}, repo_root=sender_repo)
        candidate = result["candidates"][0]
        assert candidate["status"] == _VERDICT_VERIFIED

    def test_absent_no_anchor_no_anchor_ref_commit_gone_is_gone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Same pre-A2 shape as above, but the commit object is also gone
        -- nothing left to call this delivered."""
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        gone_sha = "3" * 40
        filename = "2026-09-11-someone-truly-gone.md"

        _write_sent_records(sender_repo, [{
            "sent_at": "2026-09-09T13:00:00Z",
            "to": "example-retrieval-repo-em",
            "topic": "truly-gone",
            "delivery_commit_sha": gone_sha,
            "delivered_to": f"cross-repo/inbox/{filename}",
        }])

        result = _memo_check_deliveries({"dry_run": True}, repo_root=sender_repo)
        candidate = result["candidates"][0]
        assert candidate["status"] == _VERDICT_GONE

    def test_receiver_not_on_this_machine_is_not_checkable_even_with_anchor_ref(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The not-checked-out-here refusal fires before any presence or
        anchor read is attempted -- a receiver absent from this machine
        says nothing about delivery, restorable included."""
        sender_repo = _make_sender_git_repo(tmp_path)
        claude_home = _make_claude_home(tmp_path, {})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))

        _write_sent_records(sender_repo, [{
            "sent_at": "2026-09-09T13:00:00Z",
            "to": "some-unregistered-em",
            "topic": "unreachable-with-anchor-ref",
            "delivery_commit_sha": "4" * 40,
            "delivered_to": "cross-repo/inbox/whatever.md",
            "anchor_ref": ANCHOR_REF_PREFIX + "whatever.md/" + "4" * 40,
        }])

        result = _memo_check_deliveries({"dry_run": True}, repo_root=sender_repo)
        candidate = result["candidates"][0]
        assert candidate["status"] == _VERDICT_NOT_CHECKABLE


# ---------------------------------------------------------------------------
# Body `discharges:` line without a frontmatter block
# ---------------------------------------------------------------------------

_DISCHARGES_BODY = "discharges:\n  closure_key: x\n"


class TestBodyDischargesWithoutBlock:
    def test_body_line_without_frontmatter_block_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        monkeypatch.setenv("CLAUDE_HOME", str(_make_claude_home(tmp_path, {})))
        _write_draft(sender_repo, "body-discharges", body=_DISCHARGES_BODY)
        result = _memo_send({"dry_run": False, "topic": "body-discharges"}, repo_root=sender_repo)
        assert result["exit_code"] == 1
        assert result["acted"] == []
        assert "gate_liveness.emit_discharge" in capsys.readouterr().err

    def test_indented_body_line_is_refused(self) -> None:
        from coordinator_core.ops.fleet.memo_send import _body_discharges_without_block
        assert _body_discharges_without_block({}, "prose\n  discharges: yes\n")

    def test_frontmatter_block_passes(self) -> None:
        from coordinator_core.ops.fleet.memo_send import _body_discharges_without_block
        assert not _body_discharges_without_block(
            {"discharges": {"closure_key": {}}}, _DISCHARGES_BODY,
        )

    def test_no_discharges_anywhere_passes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        monkeypatch.setenv(
            "CLAUDE_HOME", str(_make_claude_home(tmp_path, {"project_rag": receiver_repo})),
        )
        _write_draft(sender_repo, "plain-body", body="It discharges: nothing.\n")
        result = _memo_send({"dry_run": True, "topic": "plain-body"}, repo_root=sender_repo)
        assert result["exit_code"] == 0


class TestDischargesBlockSurvivesDelivery:
    def test_full_send_delivers_frontmatter_discharges_block(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        receiver_repo = _make_receiver_git_repo(tmp_path)
        monkeypatch.setenv(
            "CLAUDE_HOME", str(_make_claude_home(tmp_path, {"project_rag": receiver_repo})),
        )
        draft = _write_draft(sender_repo, "carries-discharge", body="Landed.\n\ndischarges: see frontmatter\n")
        text = draft.read_text(encoding="utf-8")
        block = (
            "discharges:\n"
            "  closure_key:\n"
            "    kind: deliverable\n"
            "    id: some-deliverable\n"
            "  evidence: inline\n"
            "  landed_at: 2026-10-01\n"
        )
        draft.write_text(text.replace('kind: "fyi"\n', 'kind: "fyi"\n' + block, 1),
                         encoding="utf-8", newline="\n")
        _git(sender_repo, "add", "--", "state/memo-outbox/carries-discharge.md")
        _git(sender_repo, "commit", "-m", "stage discharge draft")

        result = _memo_send({"dry_run": False, "topic": "carries-discharge"}, repo_root=sender_repo)

        assert result["exit_code"] == 0, result
        from coordinator_core.ops.fleet.memo_send import parse_frontmatter
        dfm = parse_frontmatter(_delivered_text(receiver_repo))["frontmatter"]
        assert dfm["discharges"] == {
            "closure_key": {"kind": "deliverable", "id": "some-deliverable"},
            "evidence": "inline",
            "landed_at": "2026-10-01",
        }
