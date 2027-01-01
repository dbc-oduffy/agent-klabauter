"""review.reverify list mode measures a source-only run's comments and provenance from work entry."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.commenting import authorship
from coordinator_core.testing import git_setup
from coordinator_core.git import git_objects
from coordinator_core.ops import review_reverify as rr
from coordinator_core.ops.dispatch_emit import kept_work, review_edits, write_baseline
from coordinator_core.ops.dispatch_emit import source_only_contract as soc
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.review_slice_id import run_prep_slice_prefix
from coordinator_core.session.machinery_paths import share_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "ask-20261222T000000-abcdef"
SESSION = "sess-own"
MOD = "pkg/mod.py"
NEW = "pkg/new.py"

EARLIER = "# this was added before entry\n"
PENDING = "# this sat uncommitted at entry\n"
ROW = "# this is what the row added\n"


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()


def _put(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _commit(root: Path, message: str) -> str:
    _git(["add", "-A"], root)
    _git(["commit", "-q", "-m", f"{message}\n\nSession-Id: abc-123"], root)
    return _git(["rev-parse", "HEAD"], root)


class Run:
    """A run base, an agent commit after it, then a stage whose work entry may hold uncommitted lines."""

    def __init__(self, tmp_path: Path, *, pending: str = "", pad: str = ""):
        root = self.root = tmp_path / "repo"
        root.mkdir()
        _git(["init", "-q"], root)
        _git(["config", "user.email", "t@example.com"], root)
        _git(["config", "user.name", "t"], root)
        _git(["config", "core.autocrlf", "false"], root)
        (root / ".git" / "info" / "exclude").write_text("state/\n.coordinator-local/\n", encoding="utf-8")
        start = pad + "VALUE = 1\n"
        _put(root, MOD, start)
        self.base = _commit(root, "base")
        _put(root, MOD, start + EARLIER)
        self.earlier = self.head = _commit(root, "before work entry")
        self.entry = start + EARLIER + pending
        _put(root, MOD, self.entry)
        self.prefix = run_prep_slice_prefix(RUN, self.base)

    def row(self, text: str = "OTHER = 2\n" + ROW) -> None:
        _put(self.root, MOD, self.entry + text)

    def land(self) -> str:
        return _commit(self.root, "the row lands")

    def source_only(self, entries: dict | None = None) -> None:
        """Record the drain: each path's entry text (None: absent) and its current bytes."""
        entries = entries or {MOD: self.entry}
        common = write_baseline.common_dir_for(self.root)

        def _blob(data):
            if data is None:
                return None
            write_baseline.persist_raw(common, data)
            sha = kept_work.blob_sha(data)
            assert git_objects.read_object(common, sha) is not None
            return sha

        paths = {
            path: {
                "entry_blob": _blob(None if text is None else text.encode("utf-8")),
                "post_blob": _blob((self.root / path).read_bytes()),
            }
            for path, text in entries.items()
        }
        record = record_dir(self.root, RUN)
        record.mkdir(parents=True, exist_ok=True)
        manifest = json.dumps({"rows": [], "head_sha": self.head}).encode("utf-8")
        (record / "manifest.json").write_bytes(manifest)
        (record / soc.RESULT_NAME).write_text(json.dumps({"paths": paths}), encoding="utf-8")
        soc.write_record(self.root, RUN, {
            "run_id": RUN, "plan_path": "docs/p.md", "receipt_sha256": "r",
            "manifest_sha256": hashlib.sha256(manifest).hexdigest(), "rows": ["C0"], "fence": list(entries),
            "script_path": "s.mjs", "script_sha256": "s", "owed": {},
        })

    def listed(self, **kw) -> dict:
        snap = Path(share_dir(str(self.root), SESSION)) / f"{self.prefix}.pre-review"
        snap.mkdir(parents=True, exist_ok=True)
        files = {p: hashlib.sha256((self.root / p).read_bytes()).hexdigest() for p in (MOD,)}
        for path in files:
            (snap / files[path]).write_bytes((self.root / path).read_bytes())
        (snap / "manifest.json").write_text(json.dumps({
            "base": self.base, "recorded_at": "2026-12-22T00:00:00Z", "paths": list(files), "files": files,
        }), encoding="utf-8")
        return rr.review_reverify(
            self.root, base=self.base, slice_prefix=self.prefix, session_id=SESSION, **{"run_key": RUN, **kw},
        )


@pytest.fixture(autouse=True)
def _no_review_writes(monkeypatch):
    monkeypatch.setattr(review_edits, "review_writes", lambda *_a, **_k: {})


def _texts(reply: dict) -> list:
    return sorted(row["text"].strip() for row in reply["comment_findings"])


def _commits(reply: dict) -> set:
    return {row["commit"] for row in reply["provenance_findings"]}


def test_a_landed_row_is_measured_from_work_entry(tmp_path):
    run = Run(tmp_path)
    run.row()
    landed = run.land()
    run.source_only()

    out = run.listed()

    assert out["error"] is None
    assert _texts(out) == [ROW.strip()]
    assert _commits(out) == {landed}


def test_the_run_id_is_read_from_a_run_prep_prefix(tmp_path):
    run = Run(tmp_path)
    run.row()
    run.land()
    run.source_only()

    assert _texts(run.listed(run_key="")) == [ROW.strip()]


def test_without_a_result_the_same_fixture_raises_both(tmp_path):
    run = Run(tmp_path)
    run.row()
    landed = run.land()
    _put(run.root, MOD, (run.root / MOD).read_text(encoding="utf-8") + "LATER = 3\n")

    out = run.listed()

    assert _texts(out) == sorted([EARLIER.strip(), ROW.strip()])
    assert _commits(out) == {run.earlier, landed}


@pytest.mark.parametrize("committed", [True, False])
def test_a_comment_uncommitted_at_work_entry_is_not_raised(tmp_path, committed):
    run = Run(tmp_path, pending=PENDING)
    run.row()
    if committed:
        run.land()
    run.source_only()
    if not committed:
        _put(run.root, "pkg/peer.py", "x = 1\n")

    out = run.listed()

    assert out["error"] is None
    assert PENDING.strip() not in _texts(out)
    assert EARLIER.strip() not in _texts(out)
    assert _texts(out) == ([ROW.strip()] if committed else [])


def test_an_oversize_file_is_measured_from_work_entry(tmp_path):
    pad = "".join(f"def f{i}():\n    return {i}\n\n\n" for i in range(2500))
    assert len(pad) > rr.OVERSIZE_CHARS
    run = Run(tmp_path, pending="\n\ndef pending():\n    " + PENDING + "    return 1\n", pad=pad)
    run.row("\n\ndef row():\n    " + ROW + "    return 2\n")
    run.land()
    run.source_only()

    out = run.listed()

    assert out["error"] is None
    assert _texts(out) == [ROW.strip()]


def test_a_path_absent_at_work_entry_is_the_rows_own(tmp_path):
    run = Run(tmp_path)
    _put(run.root, NEW, "A = 1\n" + ROW)
    run.land()
    run.source_only({MOD: run.entry, NEW: None})

    out = run.listed()

    assert out["error"] is None
    assert [(r["path"], r["text"].strip()) for r in out["comment_findings"]] == [(NEW, ROW.strip())]


def _landed(tmp_path) -> Run:
    run = Run(tmp_path)
    run.row()
    run.land()
    run.source_only()
    return run


@pytest.mark.parametrize("verb", ["log", "cat-file"])
def test_a_failed_git_call_from_work_entry_is_an_error_and_raises_nothing(tmp_path, monkeypatch, verb):
    run = _landed(tmp_path)
    real = authorship.default_runner
    monkeypatch.setattr(
        authorship, "default_runner",
        lambda args, cwd, stdin: None if args[0] == verb else real(args, cwd, stdin),
    )

    out = run.listed()

    assert f"from work entry failed: git {verb}" in out["error"]
    assert out["comment_findings"] == [] and out["provenance_findings"] == []


@pytest.mark.parametrize("victim, text", [
    (soc.RESULT_NAME, "{"),
    ("manifest.json", json.dumps({"rows": [], "head_sha": "0" * 40})),
    (soc.RECORD_NAME, "{"),
])
def test_an_unreadable_work_entry_is_an_error_and_never_falls_back(tmp_path, victim, text):
    run = _landed(tmp_path)
    (record_dir(run.root, RUN) / victim).write_text(text, encoding="utf-8")

    out = run.listed()

    assert "comment scan from work entry failed" in out["error"]
    assert out["comment_findings"] == [] and out["provenance_findings"] == []
