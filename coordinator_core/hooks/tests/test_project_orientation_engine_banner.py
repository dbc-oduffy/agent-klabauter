"""Engine banner: names the published engine, or says to fetch it; never a agent-klabauter tree."""

from __future__ import annotations

from coordinator_core.hooks import project_orientation as po
import pytest

_FETCH = "Engine: none - fetch agent-klabauter (github.com/dbc-oduffy/agent-klabauter)"


def _banner(monkeypatch, root, klass) -> str:
    monkeypatch.setattr(po, "_resolve_engine_root_with_class", lambda: (root, klass))
    monkeypatch.setattr(po, "_branch_boot", lambda _r: "main")
    out: list = []
    po._engine_resolution_banner(out)
    return "".join(out)


def test_published_engine_names_the_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _banner(monkeypatch, "/x/klabauter", po.RESOLUTION_RESOLVED_ENGINE)
    assert "published mirror" in text
    assert "/x/klabauter" in text
    assert "fetch agent-klabauter" not in text


def test_live_tree_is_never_reported_as_the_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _banner(monkeypatch, "/x/live", po.RESOLUTION_LIVE_WORKING_TREE)
    assert _FETCH in text
    assert "live tree" not in text
    assert "/x/live" not in text


def test_unresolved_engine_says_how_to_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _FETCH in _banner(monkeypatch, None, None)


def test_resolver_raising_degrades_to_fetch_banner(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom():
        raise RuntimeError("no engine")

    monkeypatch.setattr(po, "coordinator_engine_root_with_class", boom)
    out: list = []
    po._engine_resolution_banner(out)
    assert _FETCH in "".join(out)

