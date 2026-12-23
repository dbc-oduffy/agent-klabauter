import json

import pytest

from coordinator_core.ops.dispatch_emit import family_availability as fa
from coordinator_core.ops.workflow_fire import backend_preflight as bp


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setattr(fa, "_marker_path", lambda: tmp_path / "family-availability.json")


def _never(*a, **k):
    raise AssertionError("a process was spawned")


def _codex_env(tmp_path, with_auth):
    home = tmp_path / "codexhome"
    home.mkdir()
    if with_auth:
        (home / "auth.json").write_text(json.dumps({"auth_mode": "chatgpt"}))
    return {"CODEX_HOME": str(home)}


def test_codex_logged_out_refused_no_spawn(tmp_path):
    out = bp.preflight("codex", env=_codex_env(tmp_path, False), run=_never)
    assert out["refused"] == "auth_expired" and out["backend"] == "codex"


def test_codex_logged_in_ok_no_spawn(tmp_path):
    assert bp.preflight("codex", env=_codex_env(tmp_path, True), run=_never) == {"status": "ok"}


def test_marker_refuses_with_reason(tmp_path):
    fa.mark_unavailable("codex", "HTTP 402 out of credit")
    out = bp.preflight("codex", env=_codex_env(tmp_path, True), run=_never)
    assert out == {"refused": "credit_exhausted", "backend": "codex", "detail": "HTTP 402 out of credit"}


def test_claude_unprobed_even_when_marked():
    fa.mark_unavailable("claude", "x")
    assert bp.preflight("claude", run=_never) == {"status": "unprobed"}


@pytest.mark.parametrize("backend", ["grok", "mistral", "muse"])
def test_unprobed_backends(backend):
    assert bp.preflight(backend, run=_never) == {"status": "unprobed"}


def test_marker_refuses_unprobed_backend():
    fa.mark_unavailable("grok", "quota")
    assert bp.preflight("grok", run=_never)["refused"] == "credit_exhausted"


def test_agy_api_key_route_key_present_and_absent(monkeypatch):
    monkeypatch.setattr("sys.platform", "linux")
    on = {"CODEX_RUNNER_ALLOW_API_KEY": "1"}
    assert bp.preflight("agy", env={**on, "GEMINI_API_KEY": "k"}, run=_never) == {"status": "ok"}
    out = bp.preflight("agy", env=on, run=_never)
    assert out["refused"] == "auth_expired" and out["backend"] == "agy"


def test_agy_oauth_route_without_key_is_unprobed_not_refused(monkeypatch):
    monkeypatch.setattr("sys.platform", "linux")
    out = bp.preflight("agy", env={}, run=_never)
    assert out == {"status": "unprobed", "detail": "agy OAuth sign-in not probed"}


def test_probe_exception_is_unprobed(monkeypatch):
    def boom(env=None):
        raise RuntimeError("nope")

    monkeypatch.setattr(bp.resolve, "auth_mode", boom)
    out = bp.preflight("codex", run=_never)
    assert out["status"] == "unprobed" and "nope" in out["detail"]


def test_unknown_backend_raises():
    with pytest.raises(ValueError):
        bp.preflight("nope")


def test_classify():
    assert bp.classify_backend_error("agy", "429 RESOURCE_EXHAUSTED") == "credit_exhausted"
    assert bp.classify_backend_error("codex", "ok\nnot logged in") == "auth_expired"
    assert bp.classify_backend_error("codex", "HTTP 402 payment required") == "credit_exhausted"
    assert bp.classify_backend_error("codex", "all fine") is None
    assert bp.classify_backend_error("codex", "") is None
    prose = json.dumps({"type": "message", "text": "mind the rate limit"})
    assert bp.classify_backend_error("codex", prose) is None
