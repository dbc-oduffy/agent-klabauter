"""review.reverify list mode names a missing input in its error reply instead of raising."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ops import review_reverify as rr
from coordinator_core.ops.dispatch_emit import review_edits
from coordinator_core.session.machinery_paths import share_dir

SESSION = "sess-own"
PREFIX = "prep-t"
BASE = "abc1234"


@pytest.fixture
def root(tmp_path, monkeypatch):
    data = b"VALUE = 1\n"
    (tmp_path / "pkg").mkdir()
    sha = hashlib.sha256(data).hexdigest()
    snap = Path(share_dir(str(tmp_path), SESSION)) / f"{PREFIX}.pre-review"
    snap.mkdir(parents=True)
    (snap / sha).write_bytes(data)
    (snap / "manifest.json").write_text(
        json.dumps({
            "base": BASE,
            "recorded_at": "2026-10-19T00:00:00Z",
            "paths": ["pkg/mod.py"],
            "files": {"pkg/mod.py": sha},
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(review_edits, "review_writes", lambda *_a, **_k: {})
    (tmp_path / "pkg/mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    return tmp_path


def _list(root):
    return rr._handler({"base": BASE, "slice_prefix": PREFIX, "session_id": SESSION}, root)


def test_a_missing_input_is_named_in_the_error(root, monkeypatch):
    missing = str(root / "state" / "tests-index.json")

    def gone(*_a, **_k):
        raise FileNotFoundError(2, "No such file or directory", missing)

    monkeypatch.setattr(rr, "tracked_test_bytes", gone)
    out = _list(root)
    assert out["error"] == f"list input missing: {missing}"
    assert out["owned"] == []
    assert out["edited"] == ["pkg/mod.py"]


def test_a_nameless_missing_input_still_answers_an_error(root, monkeypatch):
    def gone(*_a, **_k):
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(rr, "tracked_test_bytes", gone)
    out = _list(root)
    assert out["error"] == "list input missing: No such file or directory"


def test_a_present_input_has_no_error(root, monkeypatch):
    monkeypatch.setattr(rr, "tracked_test_bytes", lambda *_a, **_k: [])
    assert _list(root)["error"] is None
