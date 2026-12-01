"""The queue grant refuses any held entry whose principal, spec, payload, repo or mint changed after it was issued."""

from __future__ import annotations

import pytest

from coordinator_core.ops.workflow_fire import authority, headless_em_grant, queue_grant

SHA = "a" * 64
SPEC = {"backend": "codex", "executor": "headless", "notify_to": "peer", "caller_session_id": "s1", "private_engine": None, "start": True}
MINT = {"run_id": "ask-20261104T090000-aaaaaa", "script_path": "state/warp/x.mjs", "sha256": "b" * 64, "fire_args": {"runToken": "t"}}


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))


def _issue(tmp_path, role="em", verified=False, spec=None):
    who = authority.Principal("s1", role, {}, verified)
    spec = dict(spec or SPEC)
    spec["principal"] = {"session_id": "s1", "role": role, "grant_verified": verified}
    token = queue_grant.issue(who, SHA, spec, repo_root=str(tmp_path))
    return {**spec, "token": token}


def _verify(spec, tmp_path, sha=SHA, minted=None):
    return queue_grant.verify(spec, sha, str(tmp_path), minted)


def test_an_issued_grant_verifies_and_a_bound_mint_verifies_only_with_its_own_values(tmp_path):
    spec = _issue(tmp_path)
    assert _verify(spec, tmp_path) is True
    assert _verify(spec, tmp_path, minted=MINT) is False
    assert queue_grant.bind(spec["token"], MINT["run_id"], MINT["script_path"], MINT["sha256"], MINT["fire_args"]) is True
    assert _verify(spec, tmp_path, minted=MINT) is True
    for key, value in (("run_id", "ask-20261104T090000-bbbbbb"), ("script_path", "other.mjs"), ("sha256", "c" * 64), ("fire_args", {"runToken": "x"})):
        assert _verify(spec, tmp_path, minted={**MINT, key: value}) is False, key


@pytest.mark.parametrize(
    "edit",
    [
        lambda s: {**s, "principal": {**s["principal"], "role": "workflow-agent"}},
        lambda s: {**s, "principal": {**s["principal"], "grant_verified": True}},
        lambda s: {**s, "principal": {**s["principal"], "session_id": "s2"}},
        lambda s: {**s, "backend": "muse"},
        lambda s: {**s, "notify_to": "elsewhere"},
        lambda s: {**s, "caller_session_id": "s9"},
        lambda s: {**s, "private_engine": "x"},
    ],
)
def test_an_edited_principal_or_spec_field_no_longer_verifies(tmp_path, edit):
    assert _verify(edit(_issue(tmp_path)), tmp_path) is False


def test_an_edited_payload_a_moved_repo_a_missing_or_revoked_grant_do_not_verify(tmp_path):
    spec = _issue(tmp_path)
    assert _verify(spec, tmp_path, sha="d" * 64) is False
    assert queue_grant.verify(spec, SHA, str(tmp_path / "elsewhere")) is False
    assert _verify({k: v for k, v in spec.items() if k != "token"}, tmp_path) is False
    assert _verify({**spec, "token": "0" * 64}, tmp_path) is False
    queue_grant.revoke(spec["token"])
    assert _verify(spec, tmp_path) is False


def test_a_grant_verified_principal_needs_its_headless_em_grant_to_still_stand(tmp_path):
    with pytest.raises(ValueError):
        _issue(tmp_path, role="unknown", verified=True)
    headless_em_grant.write_headless_em_grant("s1", "codex")
    spec = _issue(tmp_path, role="unknown", verified=True)
    assert _verify(spec, tmp_path) is True
    headless_em_grant.grant_path("s1").unlink()
    assert _verify(spec, tmp_path) is False
    headless_em_grant.write_headless_em_grant("s1", "codex")
    assert _verify(spec, tmp_path) is False


def test_a_plain_em_grant_needs_no_headless_grant_file(tmp_path):
    assert _verify(_issue(tmp_path), tmp_path) is True
