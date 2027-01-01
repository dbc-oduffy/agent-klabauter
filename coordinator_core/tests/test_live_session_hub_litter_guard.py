
from __future__ import annotations

import os

import pytest

from coordinator_core import conftest as cc_conftest
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.testing import hub_witness
from pathlib import Path


@pytest.fixture(autouse=True)
def _witness_watches_the_tmp_hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(hub_witness.HUB_ENV, str(hub_for_common(tmp_path)))
    monkeypatch.setenv(hub_witness.FILE_ENV, str(tmp_path / "journal"))


def test_a_nested_run_without_a_worker_id_keeps_its_inherited_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in (hub_witness.FILE_ENV, hub_witness.HUB_ENV):
        monkeypatch.setitem(hub_witness._STATE, key, hub_witness._STATE[key])
    inherited = str(tmp_path / "gw3")
    monkeypatch.setenv(hub_witness.FILE_ENV, inherited)
    monkeypatch.setenv(hub_witness.TRACE_ENV, inherited)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    assert cc_conftest._wire_hub_witness() == inherited
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1")
    assert cc_conftest._wire_hub_witness() == str(tmp_path / "gw1")
    assert os.environ[hub_witness.TRACE_ENV] == str(tmp_path / "gw1")


def test_a_fixture_named_dir_created_during_a_test_fails_loudly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hub = hub_for_common(tmp_path)
    hub.mkdir()
    monkeypatch.setattr(cc_conftest, "_LIVE_HUB", str(hub))
    gen = cc_conftest._no_new_live_session_hub_entries.__wrapped__()
    next(gen)
    (hub / "sess-abc").mkdir()
    with pytest.raises(AssertionError, match="sess-abc"):
        try:
            next(gen)
        except StopIteration:
            pass


def test_a_uuid_shaped_dir_is_never_flagged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hub = hub_for_common(tmp_path)
    hub.mkdir()
    monkeypatch.setattr(cc_conftest, "_LIVE_HUB", str(hub))
    gen = cc_conftest._no_new_live_session_hub_entries.__wrapped__()
    next(gen)
    (hub / "3f2a1c9e-0000-4000-8000-0000000000aa").mkdir()
    with pytest.raises(StopIteration):
        next(gen)


def test_a_registered_harness_session_is_never_flagged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import harness_registry

    hub = hub_for_common(tmp_path)
    hub.mkdir()
    monkeypatch.setattr(cc_conftest, "_LIVE_HUB", str(hub))
    monkeypatch.setattr(harness_registry, "snapshot", lambda: {"not-a-uuid-peer": object()})
    gen = cc_conftest._no_new_live_session_hub_entries.__wrapped__()
    next(gen)
    (hub / "not-a-uuid-peer").mkdir()
    with pytest.raises(StopIteration):
        next(gen)


def test_an_absent_hub_is_not_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cc_conftest, "_LIVE_HUB", str(tmp_path / "nope"))
    gen = cc_conftest._no_new_live_session_hub_entries.__wrapped__()
    next(gen)
    with pytest.raises(StopIteration):
        next(gen)


def _mint(hub, name, stable_pid):
    import json

    d = hub / name
    d.mkdir()
    if stable_pid is not None:
        (d / "meta.json").write_text(json.dumps({"stable_pid": stable_pid}), encoding="utf-8")
    return d


def test_our_own_sessions_dir_is_still_our_leak(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hub = hub_for_common(tmp_path)
    hub.mkdir()
    monkeypatch.setattr(cc_conftest, "_LIVE_HUB", str(hub))
    monkeypatch.setenv("CLAUDE_PID", "20204")
    gen = cc_conftest._no_new_live_session_hub_entries.__wrapped__()
    next(gen)
    _mint(hub, "sess-abc", "20204")
    with pytest.raises(AssertionError, match="sess-abc"):
        try:
            next(gen)
        except StopIteration:
            pass


def test_a_dir_with_no_meta_json_is_still_flagged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hub = hub_for_common(tmp_path)
    hub.mkdir()
    monkeypatch.setattr(cc_conftest, "_LIVE_HUB", str(hub))
    monkeypatch.setenv("CLAUDE_PID", "20204")
    gen = cc_conftest._no_new_live_session_hub_entries.__wrapped__()
    next(gen)
    _mint(hub, "altlive-probe", None)
    with pytest.raises(AssertionError, match="altlive-probe"):
        try:
            next(gen)
        except StopIteration:
            pass


@pytest.mark.parametrize("meta_body", ["{ not json", "{}", '{"stable_pid": ""}'])
def test_an_unusable_stamp_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, meta_body) -> None:
    hub = hub_for_common(tmp_path)
    hub.mkdir()
    monkeypatch.setattr(cc_conftest, "_LIVE_HUB", str(hub))
    monkeypatch.setenv("CLAUDE_PID", "20204")
    gen = cc_conftest._no_new_live_session_hub_entries.__wrapped__()
    next(gen)
    d = hub / "sess-1"
    d.mkdir()
    (d / "meta.json").write_text(meta_body, encoding="utf-8")
    with pytest.raises(AssertionError, match="sess-1"):
        try:
            next(gen)
        except StopIteration:
            pass


class _FakeRequest:
    def __init__(self, nodeid) -> None:
        self.node = type("N", (), {"nodeid": nodeid})()


def test_append_guard_names_the_test_that_wrote_the_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hub = hub_for_common(tmp_path)
    (hub / "test-c8-litter").mkdir(parents=True)
    # Backdated: a write in the same mtime tick as the mkdir would read as no change.
    os.utime(hub / "test-c8-litter", ns=(1_000_000_000, 1_000_000_000))
    monkeypatch.setattr(cc_conftest, "_LIVE_HUB", str(hub))
    monkeypatch.setattr(cc_conftest, "_hub_entry_writers", {})
    monkeypatch.setattr(cc_conftest, "_hub_written", set())

    with pytest.raises(pytest.fail.Exception) as excinfo:
        with cc_conftest._watch_preexisting_hub_litter(str(hub)):
            writer = cc_conftest._no_writes_into_live_hub_entries.__wrapped__(
                _FakeRequest("tests/test_writer.py::test_the_writer")
            )
            next(writer)
            (hub / "test-c8-litter" / "notes.json").write_text("{}", encoding="utf-8")
            with pytest.raises(AssertionError, match="test-c8-litter"):
                next(writer)
            # A later, innocent test is tearing down when the session guard fires.
            cc_conftest._record_hub_entry_writers([], "tests/test_later.py::test_innocent")

    message = str(excinfo.value)
    assert "test-c8-litter <- tests/test_writer.py::test_the_writer" in message
    assert "test_innocent" not in message


def test_append_guard_says_so_when_no_writer_was_captured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hub = hub_for_common(tmp_path)
    (hub / "test-c8-litter").mkdir(parents=True)
    # Backdated: a write in the same mtime tick as the mkdir would read as no change.
    os.utime(hub / "test-c8-litter", ns=(1_000_000_000, 1_000_000_000))
    monkeypatch.setattr(cc_conftest, "_LIVE_HUB", str(hub))
    monkeypatch.setattr(cc_conftest, "_hub_entry_writers", {})

    with pytest.raises(pytest.fail.Exception, match="writer not captured"):
        with cc_conftest._watch_preexisting_hub_litter(str(hub)):
            (hub / "test-c8-litter" / "x.json").write_text("{}", encoding="utf-8")


@pytest.mark.parametrize("our_pid", [None, "20204"])
def test_a_written_entry_is_flagged_despite_a_foreign_stamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, our_pid
) -> None:
    """A journalled write is ours whatever `stable_pid` its `meta.json` carries."""
    hub = hub_for_common(tmp_path)
    hub.mkdir()
    monkeypatch.setattr(cc_conftest, "_LIVE_HUB", str(hub))
    if our_pid is None:
        monkeypatch.delenv("CLAUDE_PID", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_PID", our_pid)
    gen = cc_conftest._no_new_live_session_hub_entries.__wrapped__()
    next(gen)
    _mint(hub, "c7-cold-fwd-probe", "19100")
    with pytest.raises(AssertionError, match="c7-cold-fwd-probe"):
        try:
            next(gen)
        except StopIteration:
            pass


_OUR_SESSION = "11111111-0000-4000-8000-000000000001"
_PEER_SESSION = "22222222-0000-4000-8000-000000000002"


_UNMINTED_SESSION = "33333333-0000-4000-8000-000000000003"


def _watch_lessons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own=frozenset({_OUR_SESSION})):
    lessons = tmp_path / "state" / "lessons"
    lessons.mkdir(parents=True)
    hub = tmp_path / "hub"
    for session in (_OUR_SESSION, _PEER_SESSION):
        (hub / session).mkdir(parents=True)
    monkeypatch.setattr(cc_conftest, "_LIVE_HUB", str(hub))
    monkeypatch.setattr(cc_conftest, "_LIVE_LESSONS_DIR", lessons)
    monkeypatch.setattr(cc_conftest, "_OWN_LIVE_STATE_DIRS", (lessons,))
    monkeypatch.setattr(cc_conftest, "_LIVE_DOE_LESSONS_OUTBOX", None)
    monkeypatch.setattr(cc_conftest, "_OWN_SESSION_IDS", own)
    gen = cc_conftest._no_live_state_corpus_writes.__wrapped__(_FakeRequest("tests/test_writer.py::test_w"))
    next(gen)
    return lessons, gen


def test_a_lesson_added_during_a_test_fails_it_and_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lessons, gen = _watch_lessons(tmp_path, monkeypatch)
    (lessons / "junk.yaml").write_text("title: x\n", encoding="utf-8")
    with pytest.raises(pytest.fail.Exception, match="junk.yaml"):
        next(gen)


def test_no_added_lesson_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, gen = _watch_lessons(tmp_path, monkeypatch)
    with pytest.raises(StopIteration):
        next(gen)


@pytest.mark.parametrize(
    "stamp, exempt",
    [
        (_PEER_SESSION, True),
        (_OUR_SESSION, False),
        (_UNMINTED_SESSION, False),
        ("sess-memcap", False),
        (None, False),
    ],
)
def test_only_a_peer_sessions_stamp_exempts_a_lesson(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stamp, exempt
) -> None:
    lessons, gen = _watch_lessons(tmp_path, monkeypatch)
    body = "title: x\nsystem:\n  linked_sessions: []\n"
    if stamp:
        body += f"  created_by_session: {stamp}\n"
    (lessons / "new.yaml").write_text(body, encoding="utf-8")
    with pytest.raises(StopIteration if exempt else pytest.fail.Exception):
        next(gen)


def test_an_unknown_own_session_exempts_no_lesson(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lessons, gen = _watch_lessons(tmp_path, monkeypatch, own=frozenset())
    (lessons / "new.yaml").write_text(f"system:\n  created_by_session: {_PEER_SESSION}\n", encoding="utf-8")
    with pytest.raises(pytest.fail.Exception):
        next(gen)


def test_the_live_lessons_folder_of_this_repo_is_watched() -> None:
    repo = Path(cc_conftest.__file__).resolve().parent.parent
    assert repo / "state" / "lessons" in cc_conftest._OWN_LIVE_STATE_DIRS


def test_an_inherited_server_route_does_not_disable_the_queue_redirect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.queue_append import _output_root_override
    from coordinator_core.telemetry import op_latency

    monkeypatch.setenv("QUEUE_APPEND_OUTPUT_ROOT", str(tmp_path))
    monkeypatch.setenv(op_latency.ROUTE_ENV, op_latency.WARM_SERVER)
    assert _output_root_override() is None
    cc_conftest._drop_inherited_execution_route()
    assert _output_root_override() == str(tmp_path)


def test_the_litter_listing_reads_sessions_without_persisting_their_folder_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.session import host_session_registry as registry

    hub = tmp_path / "hub"
    (hub / "test-c8-litter").mkdir(parents=True)
    home = tmp_path / "settings"
    (home / "host-sessions" / "codex").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(registry, "_FOLDER_STATE", {})

    assert "test-c8-litter" in cc_conftest._preexisting_hub_litter_mtimes(str(hub))
    assert not list(home.glob("cache/host-session-folder-state-*"))

    registry._FOLDER_STATE.clear()
    registry.snapshot()
    assert (home / "cache" / "host-session-folder-state-codex.json").is_file()
