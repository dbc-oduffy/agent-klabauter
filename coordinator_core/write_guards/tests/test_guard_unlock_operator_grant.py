
from __future__ import annotations

import sys
import tempfile

import pytest

from coordinator_core.session import guard_unlock_sentinel as gus
from coordinator_core.write_guards import engine
from pathlib import Path


SENTINEL_BASENAME = ".coordinator-override-worktree-guard"
GUARD_NAME = "destructive_rm"
ADVISORY_TARGET = "tasks/lessons.md"
ADVISORY_GUARD_NAME = "synthetic_advisory"


_REPO_ROOT = "/repo"


@pytest.fixture(autouse=True)
def _isolated_tempdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # A fake "/repo" is a new top-level entry under the drive root and trips
    # block_drive_root_new_dir_write; payload paths must live under tmp_path.
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(sys.modules[__name__], "_REPO_ROOT", str(repo))
    yield


@pytest.fixture
def floor_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hard-deny under a deny_registry name: the unlock seam only matters for a deny that
    survives the policy point, and no shipped write guard is both hard-deny and registered."""
    deny = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "floor deny for testing",
        }
    }
    guard = engine._Guard(GUARD_NAME, "hard-deny", ["Write"], 5, lambda p: dict(deny))
    monkeypatch.setattr(engine, "_discover_guards", lambda: ([guard], []))


def _payload(session_id, tool_name: str = "Write", file_path=None):
    p = {
        "tool_name": tool_name,
        "tool_input": {"file_path": file_path or "%s/%s" % (_REPO_ROOT, SENTINEL_BASENAME)},
    }
    if session_id is not None:
        p["session_id"] = session_id
    return p


def _is_deny(out):
    if out is None:
        return False
    return out.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


@pytest.mark.usefixtures("floor_guard")
class TestAbsentSentinelDenies:

    def test_no_sentinel_denies(self) -> None:
        out = engine.evaluate(_payload("sess-1"))
        assert _is_deny(out)


@pytest.mark.usefixtures("floor_guard")
class TestPresentSentinelGrantsOnce:
    def test_sentinel_allows(self) -> None:
        gus.sentinel_path("sess-1", GUARD_NAME).write_text("", encoding="utf-8")
        out = engine.evaluate(_payload("sess-1"))
        assert not _is_deny(out)

    def test_one_shot_re_denies_on_immediate_retry(self) -> None:
        gus.sentinel_path("sess-1", GUARD_NAME).write_text("", encoding="utf-8")
        first = engine.evaluate(_payload("sess-1"))
        assert not _is_deny(first)
        second = engine.evaluate(_payload("sess-1"))
        assert _is_deny(second)

    def test_sentinel_file_is_consumed_from_disk(self) -> None:
        p = gus.sentinel_path("sess-1", GUARD_NAME)
        p.write_text("", encoding="utf-8")
        engine.evaluate(_payload("sess-1"))
        assert not p.exists()


@pytest.mark.usefixtures("floor_guard")
class TestPerGuardIsolation:
    def test_sentinel_for_a_different_guard_does_not_clear_this_one(self) -> None:
        gus.sentinel_path("sess-1", "other_guard").write_text("", encoding="utf-8")
        out = engine.evaluate(_payload("sess-1"))
        assert _is_deny(out)


@pytest.mark.usefixtures("floor_guard")
class TestPerSessionIsolation:
    def test_peer_session_sentinel_does_not_clear_ours(self) -> None:
        gus.sentinel_path("peer-session", GUARD_NAME).write_text("", encoding="utf-8")
        out = engine.evaluate(_payload("sess-1"))
        assert _is_deny(out)


@pytest.mark.usefixtures("floor_guard")
class TestUnresolvableSessionIdFailsClosed:
    def test_missing_session_id_denies_even_with_a_sentinel_on_disk(self) -> None:
        gus.sentinel_path("", GUARD_NAME).write_text("", encoding="utf-8")
        out = engine.evaluate(_payload(None))
        assert _is_deny(out)

    def test_empty_string_session_id_denies(self) -> None:
        gus.sentinel_path("", GUARD_NAME).write_text("", encoding="utf-8")
        out = engine.evaluate(_payload(""))
        assert _is_deny(out)


class TestAdvisoryGuardNeverConsultsUnlock:

    @pytest.fixture(autouse=True)
    def _advisory_guard(self, monkeypatch):
        def advise(_payload):
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "advice"}}

        guard = engine._Guard(ADVISORY_GUARD_NAME, "advisory", ["Write"], 5, advise)
        monkeypatch.setattr(engine, "_discover_guards", lambda: ([guard], []))

    def _advisory_payload(self, session_id):
        return _payload(
            session_id,
            file_path="%s/%s" % (_REPO_ROOT, ADVISORY_TARGET),
        )

    def test_fires_as_advisory_regardless_of_sentinel(self) -> None:
        out = engine.evaluate(self._advisory_payload("sess-1"))
        assert not _is_deny(out)
        assert out is not None
        assert (
            out.get("hookSpecificOutput", {}).get("permissionDecision")
            is None
        )

    def test_unlock_sentinel_for_the_advisory_guard_is_left_untouched(self) -> None:
        p = gus.sentinel_path("sess-1", ADVISORY_GUARD_NAME)
        p.write_text("", encoding="utf-8")
        engine.evaluate(self._advisory_payload("sess-1"))
        assert p.exists()
