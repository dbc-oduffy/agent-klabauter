"""The design table of the older-engine refusal, on invented clones and settings homes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.install import installed_source

OLD = "2026-12-01T10:00:00+00:00"
NEW = "2026-12-20T10:00:00+00:00"


@pytest.fixture(autouse=True)
def _allow_record(monkeypatch):
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


def clone(tmp_path: Path, name: str, *, head=None, published=None, stamp=None) -> Path:
    root = tmp_path / name
    package = root / "coordinator_core"
    package.mkdir(parents=True)
    for filename, text in (
        ("_engine_source_head", f"sha:{head}" if head else None),
        ("_engine_published_at", published),
        ("_engine_stamp", stamp),
    ):
        if text is not None:
            (package / filename).write_text(text + "\n", encoding="utf-8")
    return root


def put_record(home: Path, commit: str, published: str) -> None:
    path = installed_source.record_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": 1, "source": commit, "published_at": published}), encoding="utf-8")


def put_ledger(home: Path, *, entry="programs/agent-klabauter", homes=None, text=None) -> None:
    path = home / "install" / "ledger.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if text is None:
        homes = [[str(home.resolve()), str(home)]] if homes is None else homes
        text = json.dumps({"version": 1, "homes": homes, "entries": [{"id": entry}]})
    path.write_text(text, encoding="utf-8")


def assert_refused(why, *parts: str) -> None:
    assert why is not None
    for part in parts:
        assert part in why
    assert "Nothing was changed" in why
    assert installed_source.OVERRIDE in why.splitlines()[-1]


def test_nothing_installed_passes(tmp_path, home):
    assert installed_source.refusal([clone(tmp_path, "c", head="aaa", published=OLD)], home) is None


@pytest.mark.parametrize("head, published", [("new", NEW), ("other", OLD), ("new", OLD)])
def test_same_commit_or_newer_passes(tmp_path, home, head, published):
    put_record(home, "new", NEW if head == "new" else OLD)
    assert installed_source.refusal([clone(tmp_path, "c", head=head, published=published)], home) is None


def test_older_is_refused_naming_both_commits(tmp_path, home):
    put_record(home, "installedsha", NEW)
    why = installed_source.refusal([clone(tmp_path, "c", head="offeredsha", published=OLD)], home)
    assert_refused(why, "installedsha", "offeredsha")


def test_another_commit_without_publish_time_is_refused(tmp_path, home):
    put_record(home, "installedsha", OLD)
    why = installed_source.refusal([clone(tmp_path, "c", head="offeredsha")], home)
    assert_refused(why, "installedsha", "offeredsha", "unknown time")


def test_ledger_without_record_refuses_even_the_registered_engine(tmp_path, home):
    put_ledger(home)
    root = clone(tmp_path, "c", head="offeredsha", published=NEW)
    why = installed_source.refusal([root], home, root)
    assert_refused(why, "`agent-klabauter install`", "source commit unknown", "offeredsha")


@pytest.mark.parametrize("files", [{"stamp": "junk"}, {"published": NEW, "stamp": "junk"}])
def test_stamp_without_a_commit_is_refused(tmp_path, home, files):
    put_record(home, "installedsha", OLD)
    why = installed_source.refusal([clone(tmp_path, "c", **files)], home)
    assert_refused(why, "installedsha", "source commit unknown")


def test_source_tree_is_skipped_and_the_next_root_is_compared(tmp_path, home):
    put_record(home, "installedsha", NEW)
    put_ledger(home)
    tree = clone(tmp_path, "tree")
    assert installed_source.refusal([tree], home) is None
    older = clone(tmp_path, "older", head="offeredsha", published=OLD)
    assert_refused(installed_source.refusal([tree, older], home), "offeredsha", str(older))


def test_first_refused_root_is_named(tmp_path, home):
    put_record(home, "installedsha", NEW)
    newer = clone(tmp_path, "newer", head="x", published=NEW)
    first = clone(tmp_path, "first", head="firstsha", published=OLD)
    second = clone(tmp_path, "second", head="secondsha", published=OLD)
    why = installed_source.refusal([newer, first, second], home)
    assert_refused(why, "firstsha")
    assert "secondsha" not in why


def test_registered_engine_counts_without_a_record(tmp_path, home):
    registered = clone(tmp_path, "reg", head="installedsha", published=NEW)
    older = clone(tmp_path, "c", head="offeredsha", published=OLD)
    assert_refused(installed_source.refusal([older], home, registered), "installedsha", "offeredsha")


def test_the_newer_of_record_and_registered_counts(tmp_path, home):
    put_record(home, "recordsha", OLD)
    registered = clone(tmp_path, "reg", head="registeredsha", published=NEW)
    between = clone(tmp_path, "c", head="offeredsha", published="2026-12-10T00:00:00+00:00")
    assert_refused(installed_source.refusal([between], home, registered), "registeredsha")


@pytest.mark.parametrize("written", ["2026-12-20T10:00:00", "2026-12-20T10:00:00Z"])
def test_naive_and_z_suffixed_times_are_utc(tmp_path, home, written):
    put_record(home, "installedsha", written)
    older = clone(tmp_path, "older", head="a", published="2026-12-20T09:59:00Z")
    newer = clone(tmp_path, "newer", head="b", published="2026-12-20T10:01:00")
    assert_refused(installed_source.refusal([older], home), "2026-12-20 10:00Z", "2026-12-20 09:59Z")
    assert installed_source.refusal([newer], home) is None


def test_equal_times_with_different_commits_pass(tmp_path, home):
    put_record(home, "installedsha", NEW)
    assert installed_source.refusal([clone(tmp_path, "c", head="offeredsha", published=NEW)], home) is None


def test_damaged_record_alone_passes(tmp_path, home):
    put_record(home, "installedsha", "not a time")
    assert installed_source.refusal([clone(tmp_path, "c", head="a", published=OLD)], home) is None


def test_damaged_record_with_a_ledger_is_refused(tmp_path, home):
    put_record(home, "installedsha", "not a time")
    put_ledger(home, entry="programs/agent-klabauter")
    assert_refused(installed_source.refusal([clone(tmp_path, "c", head="a", published=OLD)], home), "`agent-klabauter install`")


@pytest.mark.parametrize(
    "ledger",
    [{"text": "{"}, {"text": "[]"}, {"text": '{"entries": 3}'}, {"text": '{"entries": [], "homes": 3}'}],
)
def test_unparsable_ledger_is_a_program(home, ledger):
    put_ledger(home, **ledger)
    assert installed_source.has_unrecorded_program(home)


def test_unreadable_ledger_is_a_program(home):
    (home / "install" / "ledger.json").mkdir(parents=True)
    assert installed_source.has_unrecorded_program(home)


def test_no_program(tmp_path, home):
    assert not installed_source.has_unrecorded_program(home)
    put_ledger(home, entry="hooks/x")
    assert not installed_source.has_unrecorded_program(home)
    elsewhere = tmp_path / "elsewhere"
    put_ledger(home, homes=[[str(elsewhere), str(elsewhere)]])
    assert not installed_source.has_unrecorded_program(home)
    put_ledger(home)
    assert installed_source.has_unrecorded_program(home)
    put_record(home, "a", NEW)
    assert not installed_source.has_unrecorded_program(home)


def test_ledger_copied_from_another_home_passes(tmp_path, home):
    elsewhere = tmp_path / "elsewhere"
    put_ledger(home, homes=[[str(elsewhere), str(elsewhere)]])
    assert installed_source.refusal([clone(tmp_path, "c", head="a", published=OLD)], home) is None


def test_record_writes_and_forget_removes(tmp_path, home):
    root = clone(tmp_path, "c", head="installedsha", published=NEW)
    assert installed_source.record(root, home).commit == "installedsha"
    assert installed_source.recorded(home).commit == "installedsha"
    installed_source.forget(home)
    assert not installed_source.record_path(home).exists()
    installed_source.forget(home)


def test_forget_obeys_the_mutation_switch(home, monkeypatch):
    put_record(home, "a", NEW)
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    installed_source.forget(home)
    assert installed_source.record_path(home).exists()


def test_record_of_a_source_tree_writes_nothing(tmp_path, home):
    assert installed_source.record(clone(tmp_path, "tree"), home) is None
    assert list(home.iterdir()) == []
