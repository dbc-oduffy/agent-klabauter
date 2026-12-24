
from __future__ import annotations

from coordinator_core.session_hub_path import session_dir_for
from coordinator_core.testing import git_setup

import subprocess
from pathlib import Path

from coordinator_core.ops import session_baton_mint as mint_mod
from coordinator_core.session_baton import store

import pytest

from coordinator_core.win_portability import no_console_passthrough_kwargs

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _make_repo(tmp_path):
    git_setup.run(["git", "init", "-q"], cwd=tmp_path, **no_console_passthrough_kwargs())
    git_setup.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, **no_console_passthrough_kwargs())
    git_setup.run(["git", "config", "user.name", "t"], cwd=tmp_path, **no_console_passthrough_kwargs())
    (tmp_path / "README.md").write_text("x")
    git_setup.run(["git", "add", "."], cwd=tmp_path, **no_console_passthrough_kwargs())
    git_setup.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, **no_console_passthrough_kwargs())
    return tmp_path


def _ensure_session_dir(repo: Path, sid: str) -> Path:
    sdir = session_dir_for(repo / ".git", sid)
    sdir.mkdir(parents=True, exist_ok=True)
    return sdir


def _mint(**params):
    return mint_mod._handler(dict(params))


def test_title_and_intent_accepted_and_persisted(tmp_path):
    repo = _make_repo(tmp_path)
    _ensure_session_dir(repo, "sid-ti-1")
    result = _mint(
        session_id="sid-ti-1", title="First pass", intent="fix the thing", cwd=str(repo)
    )

    assert result["exit_code"] == 0
    assert result["error"] is None

    on_disk = store.read_baton("sid-ti-1", cwd=str(repo))
    assert on_disk["title"] == "First pass"
    assert on_disk["intent"] == "fix the thing"


def test_non_string_title_rejected(tmp_path):
    repo = _make_repo(tmp_path)
    _ensure_session_dir(repo, "sid-ti-bad-title")
    result = _mint(session_id="sid-ti-bad-title", title=123, cwd=str(repo))

    assert result["exit_code"] == 1
    assert result["error"] is not None
    assert "title" in result["error"]


def test_non_string_intent_rejected(tmp_path):
    repo = _make_repo(tmp_path)
    _ensure_session_dir(repo, "sid-ti-bad-intent")
    result = _mint(session_id="sid-ti-bad-intent", intent=["not", "a", "string"], cwd=str(repo))

    assert result["exit_code"] == 1
    assert result["error"] is not None
    assert "intent" in result["error"]


def test_omitted_title_leaves_existing_title_untouched(tmp_path):
    repo = _make_repo(tmp_path)
    _ensure_session_dir(repo, "sid-ti-2")

    first = _mint(session_id="sid-ti-2", title="Keep me", cwd=str(repo))
    assert first["exit_code"] == 0

    second = _mint(session_id="sid-ti-2", prompt="unrelated call", cwd=str(repo))
    assert second["exit_code"] == 0

    on_disk = store.read_baton("sid-ti-2", cwd=str(repo))
    assert on_disk["title"] == "Keep me"


def test_omitted_intent_leaves_existing_intent_untouched(tmp_path):
    repo = _make_repo(tmp_path)
    _ensure_session_dir(repo, "sid-ti-3")

    first = _mint(session_id="sid-ti-3", intent="stay put", cwd=str(repo))
    assert first["exit_code"] == 0

    second = _mint(session_id="sid-ti-3", cwd=str(repo))
    assert second["exit_code"] == 0

    on_disk = store.read_baton("sid-ti-3", cwd=str(repo))
    assert on_disk["intent"] == "stay put"


def test_intent_is_overwritable_on_second_call(tmp_path):
    repo = _make_repo(tmp_path)
    _ensure_session_dir(repo, "sid-ti-4")

    _mint(session_id="sid-ti-4", intent="v1 understanding", cwd=str(repo))
    second = _mint(session_id="sid-ti-4", intent="v2 understanding", cwd=str(repo))
    assert second["exit_code"] == 0

    on_disk = store.read_baton("sid-ti-4", cwd=str(repo))
    assert on_disk["intent"] == "v2 understanding"


def test_title_is_overwritable_on_second_call(tmp_path):
    repo = _make_repo(tmp_path)
    _ensure_session_dir(repo, "sid-ti-5")

    _mint(session_id="sid-ti-5", title="Draft title", cwd=str(repo))
    second = _mint(session_id="sid-ti-5", title="Final title", cwd=str(repo))
    assert second["exit_code"] == 0

    on_disk = store.read_baton("sid-ti-5", cwd=str(repo))
    assert on_disk["title"] == "Final title"


def test_first_prompt_capture_once_survives_title_intent_call(tmp_path):
    repo = _make_repo(tmp_path)
    _ensure_session_dir(repo, "sid-ti-6")

    first = _mint(session_id="sid-ti-6", prompt="original prompt", cwd=str(repo))
    assert first["first_prompt"] == "original prompt"

    second = _mint(
        session_id="sid-ti-6",
        prompt="a different prompt",
        title="new title",
        intent="new intent",
        cwd=str(repo),
    )
    assert second["exit_code"] == 0
    assert second["first_prompt"] == "original prompt"

    on_disk = store.read_baton("sid-ti-6", cwd=str(repo))
    assert on_disk["first_prompt"] == "original prompt"
    assert on_disk["title"] == "new title"
    assert on_disk["intent"] == "new intent"


def test_title_only_call_on_existing_baton_reports_created_false(tmp_path):
    repo = _make_repo(tmp_path)
    _ensure_session_dir(repo, "sid-ti-7")

    first = _mint(session_id="sid-ti-7", prompt="hello", cwd=str(repo))
    assert first["created"] is True

    second = _mint(session_id="sid-ti-7", title="added later", cwd=str(repo))
    assert second["created"] is False


def test_title_only_call_mints_new_record_reports_created_true(tmp_path):
    repo = _make_repo(tmp_path)
    _ensure_session_dir(repo, "sid-ti-8")

    result = _mint(session_id="sid-ti-8", title="only a title", cwd=str(repo))
    assert result["created"] is True

    on_disk = store.read_baton("sid-ti-8", cwd=str(repo))
    assert on_disk["title"] == "only a title"
