from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import family_availability as fa


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize(
    "text",
    ["HTTP 402", "error: 402 Payment Required", "payment required", "status=402", "Payment-Required", '"code": 402', "HTTP/1.1 402"],
)
def test_payment_text_matches(text):
    assert fa.is_payment_failure(text)


@pytest.mark.parametrize(
    "text", ["connect to port 4020 failed", "", None, "rate limit 429", "pid 14027", "v1.402.3", "unauthorized 401", "line 402", "exit 402", "port 402"]
)
def test_non_payment_text_refused(text):
    assert not fa.is_payment_failure(text)


def test_mark_then_unavailable(tmp_path):
    assert not fa.is_unavailable("grok", now=1000.0)
    fa.mark_unavailable("grok", "HTTP 402", now=1000.0)
    assert fa.is_unavailable("grok", now=1001.0)
    assert not fa.is_unavailable("agy", now=1001.0)
    assert (tmp_path / "family-availability.json").is_file()
    assert not list(tmp_path.glob("*.tmp"))


def test_mark_keeps_other_families():
    fa.mark_unavailable("grok", "a", now=1000.0)
    fa.mark_unavailable("agy", "b", now=1000.0)
    assert fa.is_unavailable("grok", now=1001.0) and fa.is_unavailable("agy", now=1001.0)


def test_ttl_expiry_boundary():
    fa.mark_unavailable("grok", "x", now=1000.0)
    assert fa.is_unavailable("grok", now=1000.0 + fa.TTL_SECONDS - 1)
    assert not fa.is_unavailable("grok", now=1000.0 + fa.TTL_SECONDS)
    assert fa.TTL_SECONDS == 6 * 3600


def test_missing_file_reads_false():
    assert fa.is_unavailable("grok") is False


@pytest.mark.parametrize("body", ["{not json", "[]", '{"grok": "x"}', '{"grok": {"unavailable_at": "soon"}}', '{"grok": {}}'])
def test_corrupt_file_reads_false(tmp_path, body):
    (tmp_path / "family-availability.json").write_text(body, encoding="utf-8")
    assert fa.is_unavailable("grok", now=1000.0) is False


def test_mark_over_corrupt_file_recovers(tmp_path):
    (tmp_path / "family-availability.json").write_text("{bad", encoding="utf-8")
    fa.mark_unavailable("grok", "x", now=1000.0)
    assert json.loads((tmp_path / "family-availability.json").read_text())["grok"]["reason"] == "x"
    assert fa.is_unavailable("grok", now=1001.0)


def test_payment_kind():
    assert fa.PAYMENT_KIND == "payment"
