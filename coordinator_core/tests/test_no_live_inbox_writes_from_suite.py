"""Pins `coordinator_core/conftest.py`'s live cross-repo-inbox write guard.

The guard exists because eighteen synthetic fixture memos, sent from
`agent-klabauter-engine` with names matching this repo's own `test_memo_list.py`
fixtures, were delivered into example-retrieval-repo's REAL `state/cross-repo/inbox/` on
2026-09-04 — the `COORDINATOR_SETTINGS_HOME` vector `_quarantine_real_home`
did not close until two days later. See
`docs/plans/2026-09-12-stop-engine-memo-fixtures-reaching-a-liv.md` (C2).

Same shape as `test_live_session_hub_litter_guard.py`: both verdicts pinned
via the fixture's `.__wrapped__()` generator, plus a third check on the
import-time root-resolution leg itself — a deliberate write into a STUBBED
root only proves the diff logic, never the resolution that actually leaked.
"""

from __future__ import annotations

import pytest

from coordinator_core import conftest as cc_conftest
from pathlib import Path


def test_a_write_into_a_stubbed_live_inbox_root_fails_loudly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "peer-inbox"
    root.mkdir()
    monkeypatch.setattr(cc_conftest, "_live_inbox_roots", lambda: (str(root),))
    gen = cc_conftest._no_live_inbox_writes_from_suite.__wrapped__()
    next(gen)
    (root / "leaked-memo.md").write_text("x", encoding="utf-8")
    with pytest.raises(pytest.fail.Exception, match="leaked-memo.md"):
        try:
            next(gen)
        except StopIteration:
            pass


def test_an_external_write_during_a_test_is_not_flagged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "peer-inbox"
    root.mkdir()
    monkeypatch.setattr(cc_conftest, "_live_inbox_roots", lambda: (str(root),))
    gen = cc_conftest._no_live_inbox_writes_from_suite.__wrapped__()
    next(gen)
    # Simulates a peer process: the write bypasses this process's audit hook.
    cc_conftest._inbox_watch_roots, saved = (), cc_conftest._inbox_watch_roots
    (root / "peer-memo.md").write_text("x", encoding="utf-8")
    cc_conftest._inbox_watch_roots = saved
    with pytest.raises(StopIteration):
        next(gen)


def test_a_test_originated_rename_into_a_live_root_is_flagged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "peer-inbox"
    root.mkdir()
    monkeypatch.setattr(cc_conftest, "_live_inbox_roots", lambda: (str(root),))
    gen = cc_conftest._no_live_inbox_writes_from_suite.__wrapped__()
    next(gen)
    src = tmp_path / "draft.md"
    src.write_text("x", encoding="utf-8")
    src.rename(root / "moved-memo.md")
    with pytest.raises(pytest.fail.Exception, match="moved-memo.md"):
        try:
            next(gen)
        except StopIteration:
            pass


def test_a_clean_test_does_not_trip_the_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "peer-inbox"
    root.mkdir()
    monkeypatch.setattr(cc_conftest, "_live_inbox_roots", lambda: (str(root),))
    gen = cc_conftest._no_live_inbox_writes_from_suite.__wrapped__()
    next(gen)
    with pytest.raises(StopIteration):
        next(gen)


def test_an_absent_root_is_not_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cc_conftest, "_live_inbox_roots", lambda: (str(tmp_path / "nope"),)
    )
    gen = cc_conftest._no_live_inbox_writes_from_suite.__wrapped__()
    next(gen)
    with pytest.raises(StopIteration):
        next(gen)


def test_import_time_root_set_includes_this_repos_own_inbox() -> None:
    roots = cc_conftest._LIVE_INBOX_ROOTS
    assert any(root.endswith(("cross-repo/inbox", "cross-repo\\inbox")) for root in roots), (
        f"import-time root set {roots!r} does not include this repo's own inbox"
    )


def test_import_time_root_set_includes_a_peer_when_a_registry_exists() -> None:
    from coordinator_core.ops.fleet import _memo_resolver

    try:
        registered = _memo_resolver.read_registry_repos()
    except Exception:
        registered = {}
    if not registered:
        pytest.skip("no machine-local registry configured on this box")
    roots = cc_conftest._LIVE_INBOX_ROOTS
    assert len(roots) > 1, (
        f"registry has {len(registered)} repo(s) but import-time root set "
        f"{roots!r} resolved no peer receiver root"
    )
