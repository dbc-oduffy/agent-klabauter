"""The retired engine-mirror name stays out of live source: names, keys, paths and wrapped prose."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from coordinator_core.testing import git_setup

_REPO = Path(__file__).resolve().parents[2]

_TAIL = "klabauter"
_HEAD = re.compile("claude" + r"(?:[-_ .]|[-_]?\s*\n[\s#*/]*)?\Z")
_LOOKBACK = 160

_RECORD_DIRS = (
    "archive/", "state/", "tasks/", ".coordinator-local/", "docs/plans/", "docs/delivery/", "docs/decisions/",
    "docs/research/", "docs/problems/", "docs/pointer-index/",
)
_RECORD_FILES = frozenset({
    "coordinator_core/distill/tests/goldens/memo_triage_live_corpus.json",
    "coordinator_core/frontmatter/tests/_goldens/author_dependence_labels.json",
    "coordinator_core/frontmatter/tests/fixtures/legacy-dialect-carried-items-handoff.md",
})
# A citation of a dated record or a deliverable id keeps the name it was written under.
_CITED_HEAD = re.compile(r"(?:\d{4}-\d{2}-\d{2}[-_][\w.-]*?|dlv-[\w-]*?)" + r"claude-\Z")
# An issue number exists only in the retired repo's tracker, which the new repo does not carry over.
_CITED_TAIL = re.compile(_TAIL + r"(?:#\d|/(?:issues|pull)/\d|(?: issue| pr)? #\d)")
# external-constraint: byte copies of schemas DoE owns; they change by re-sync only.
_VENDORED = frozenset({
    "coordinator_core/frontmatter/schemas/plan-tasks.schema.json",
    "coordinator_core/frontmatter/schemas/sizing-object.schema.json",
})
# external-constraint: door.c must match the Windows-built door.exe provenance until that image is rebuilt.
_AWAITING_WINDOWS_REBUILD = frozenset({"coordinator_core/warm/door/door.c"})


def _offences(rel: str, text: str) -> "list[str]":
    low, found, at = text.lower(), [], -1
    while (at := low.find(_TAIL, at + 1)) >= 0:
        before = low[max(0, at - _LOOKBACK):at]
        if _HEAD.search(before) and not _CITED_HEAD.search(before) and not _CITED_TAIL.match(low, at):
            found.append(f"{rel}:{low.count(chr(10), 0, at) + 1}")
    return found


def _git_paths(*args: str) -> "list[str]":
    out = git_setup.run(
        ["git", "-C", str(_REPO), *args], capture_output=True, text=True, encoding="utf-8", check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    return [p for p in out.split("\0") if p and not p.startswith(_RECORD_DIRS) and p not in _RECORD_FILES]


def test_scanner_sees_every_spelling_and_skips_dated_citations():
    for text in (
        "claude" + "-klabauter", "CLAUDE" + "_KLABAUTER", "Claude" + " Klabauter", "claude" + "klabauter",
        "claude-\n    # klabauter", "claude_\nklabauter",
    ):
        assert _offences("f", text), text
    assert not _offences("f", "docs/plans/2026-07-31-" + "claude" + "-klabauter-oss-release.md")
    assert not _offences("f", "dbc-example-operator/" + "claude" + "-klabauter#34")
    assert _offences("f", "dbc-example-operator/" + "claude" + "-klabauter/issues/new")
    assert not _offences("f", "agent-klabauter")


def test_no_live_path_carries_the_retired_name():
    assert [p for p in _git_paths("ls-files", "-z") if _offences("", p)] == []


def test_no_live_source_carries_the_retired_name():
    found: "list[str]" = []
    for rel in _git_paths("-c", "grep.threads=4", "grep", "-lIiz", _TAIL, "--", *(f":!{d}" for d in _RECORD_DIRS)):
        if rel in _AWAITING_WINDOWS_REBUILD | _VENDORED:
            continue
        path = _REPO / rel
        if path.is_symlink() or not path.is_file():
            continue
        found += _offences(rel, path.read_text(encoding="utf-8", errors="replace"))
    assert found == []


def test_every_file_allowance_is_still_needed():
    for rel in sorted(_AWAITING_WINDOWS_REBUILD | _VENDORED):
        assert _offences(rel, (_REPO / rel).read_text(encoding="utf-8")), f"{rel} is clean: drop its allowance"
