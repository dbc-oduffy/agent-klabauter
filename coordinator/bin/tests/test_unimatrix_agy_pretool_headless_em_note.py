"""Unit tests for HEADLESS_EM_NOTE one-shot injection in unimatrix-agy-hook-pretool.py."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

BIN_DIR = Path(__file__).resolve().parents[1]


def _load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, BIN_DIR / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pretool = _load_module("unimatrix_agy_hook_pretool", "unimatrix-agy-hook-pretool.py")
sessionstart = _load_module("unimatrix_agy_hook_sessionstart", "unimatrix-agy-hook-sessionstart.py")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    monkeypatch.delenv("COORDINATOR_AGENT_ROLE", raising=False)
    monkeypatch.delenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))


def test_headless_em_note_contains_required_directives():
    for token in (
        "never override",
        "4-turn native sequence",
        "write_file",
        "em-submit.json",
        "omit session_id",
        "fire_wait",
        "WaitMsBeforeAsync: 10000",
        "NotificationTimeoutSeconds: 3600",
        "commit_sha",
    ):
        assert token in pretool.HEADLESS_EM_NOTE
    assert "git show --stat" not in pretool.HEADLESS_EM_NOTE
    assert sessionstart.HEADLESS_EM_NOTE == pretool.HEADLESS_EM_NOTE


def test_one_shot_injection_and_silence_on_second(monkeypatch):
    monkeypatch.setenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "tok-123")
    monkeypatch.setattr(pretool, "_proven_child", lambda conv: False)

    payload = {"conversationId": "conv-1"}
    first = pretool.pre_invocation_reply(payload)
    assert first == {"injectSteps": [{"systemMessage": {"systemMessage": pretool.HEADLESS_EM_NOTE}}]}
    assert (pretool.advisory_dir() / "conv-1.headless-em-noted").exists()

    second = pretool.pre_invocation_reply(payload)
    assert second == {}


@pytest.mark.parametrize("token", [None, "", "   "])
def test_silence_when_token_unset_or_blank(monkeypatch, token):
    if token is None:
        monkeypatch.delenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", raising=False)
    else:
        monkeypatch.setenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", token)
    monkeypatch.setattr(pretool, "_proven_child", lambda conv: False)

    reply = pretool.pre_invocation_reply({"conversationId": "conv-blank"})
    assert reply == {}
    assert not (pretool.advisory_dir() / "conv-blank.headless-em-noted").exists()


def test_child_refusal_when_proven_child(monkeypatch):
    monkeypatch.setenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "tok-123")
    monkeypatch.setattr(pretool, "_proven_child", lambda conv: True)

    reply = pretool.pre_invocation_reply({"conversationId": "conv-child"})
    assert reply == {}
    assert not (pretool.advisory_dir() / "conv-child.headless-em-noted").exists()


def test_ordering_ahead_of_queued_and_stashed(monkeypatch):
    monkeypatch.setenv("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "tok-123")
    monkeypatch.setattr(pretool, "_proven_child", lambda conv: False)
    monkeypatch.setattr(pretool, "spool_steps", lambda conv: [{"systemMessage": {"systemMessage": "queued-msg"}}])

    adv_folder = pretool.advisory_dir() / "conv-order"
    adv_folder.mkdir(parents=True, exist_ok=True)
    (adv_folder / "01.txt").write_text("stashed-msg", encoding="utf-8")

    reply = pretool.pre_invocation_reply({"conversationId": "conv-order"})
    assert reply == {
        "injectSteps": [
            {"systemMessage": {"systemMessage": pretool.HEADLESS_EM_NOTE}},
            {"systemMessage": {"systemMessage": "queued-msg"}},
            {"systemMessage": {"systemMessage": "stashed-msg"}},
        ]
    }
