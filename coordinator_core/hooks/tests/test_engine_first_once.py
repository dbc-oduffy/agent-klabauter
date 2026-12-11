"""claim_once: once-per-(session, key), fail-closed to silence."""

from __future__ import annotations

from coordinator_core.hooks import _engine_first_once as once


def test_first_claim_true_second_false():
    assert once.claim_once("sid-1", "k") is True
    assert once.claim_once("sid-1", "k") is False


def test_other_key_and_other_session_claim_independently():
    assert once.claim_once("sid-1", "a") is True
    assert once.claim_once("sid-1", "b") is True
    assert once.claim_once("sid-2", "a") is True


def test_empty_session_or_key_is_false():
    assert once.claim_once("", "k") is False
    assert once.claim_once("sid-1", "") is False


def test_unwritable_root_is_false(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setattr(once, "_sentinel_root", lambda: str(blocker / "sub"))
    assert once.claim_once("sid-1", "k") is False


def test_unsafe_characters_are_sanitized_into_the_filename(tmp_path, monkeypatch):
    monkeypatch.setattr(once, "_sentinel_root", lambda: str(tmp_path))
    assert once.claim_once("../evil/sid", "k:1") is True
    assert once.claim_once("../evil/sid", "k:1") is False
    files = [p.name for p in tmp_path.iterdir()]
    assert len(files) == 1 and "/" not in files[0] and ".." not in files[0]


def test_autouse_fixture_isolates_each_test_root(tmp_path):
    assert once._sentinel_root().startswith(str(tmp_path))
    assert once.claim_once("shared-sid", "isolation") is True


def test_keys_that_sanitize_alike_claim_independently(tmp_path, monkeypatch):
    monkeypatch.setattr(once, "_sentinel_root", lambda: str(tmp_path))
    assert once.claim_once("a:b", "k") is True
    assert once.claim_once("a_b", "k") is True
    assert once.claim_once("a:b", "k") is False
