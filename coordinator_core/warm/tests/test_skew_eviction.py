
from __future__ import annotations

import inspect
import os
import subprocess
import time
from pathlib import Path

import pytest

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

from coordinator_core import lifecycle
from coordinator_core.testing import git_setup
from coordinator_core.warm import client, skew
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.win_portability import no_console_passthrough_kwargs

_GIT_SUBPROCESS_KWARGS = {"check": True}


def _write_head_and_ref(git_dir: Path, ref_rel: str, sha: str) -> None:
    git_dir.mkdir(parents=True, exist_ok=True)
    (git_dir / "HEAD").write_text(f"ref: {ref_rel}\n", encoding="utf-8")
    ref_path = git_dir / ref_rel
    ref_path.parent.mkdir(parents=True, exist_ok=True)
    ref_path.write_text(sha + "\n", encoding="utf-8")


def test_client_token_raises_for_unstamped_clone_even_when_git_state_is_stable(tmp_path):
    root = tmp_path / "clone"
    _write_head_and_ref(root / ".git", "refs/heads/main", "a" * 40)

    with pytest.raises(skew.UnstampedEngineRootError):
        skew.compute_client_token(root)


def test_client_token_raises_for_unstamped_clone_across_a_ref_sha_change(tmp_path):
    root = tmp_path / "clone"
    _write_head_and_ref(root / ".git", "refs/heads/main", "a" * 40)

    with pytest.raises(skew.UnstampedEngineRootError):
        skew.compute_client_token(root)

    time.sleep(0.01)
    (root / ".git" / "refs" / "heads" / "main").write_text("b" * 40 + "\n", encoding="utf-8")

    with pytest.raises(skew.UnstampedEngineRootError):
        skew.compute_client_token(root)


def test_client_token_raises_for_unstamped_clone_across_a_head_branch_move(tmp_path):
    root = tmp_path / "clone"
    git_dir = root / ".git"
    _write_head_and_ref(git_dir, "refs/heads/main", "a" * 40)

    with pytest.raises(skew.UnstampedEngineRootError):
        skew.compute_client_token(root)

    time.sleep(0.01)
    _write_head_and_ref(git_dir, "refs/heads/candidate", "a" * 40)

    with pytest.raises(skew.UnstampedEngineRootError):
        skew.compute_client_token(root)


def test_client_token_ignores_a_detached_head_when_the_tree_is_stamped(tmp_path):
    """docs/plans/2026-08-19-an-engine-root-is-a-stamped-build.md § C4:
    this test pinned graceful non-raising behaviour for malformed git state
    on an UNSTAMPED tree; that subject no longer exists (unstamped now
    always raises, malformed git or not -- see the sibling tests above).
    Its surviving subject is a STAMPED tree: once a stamp is present,
    `compute_client_token` never touches `.git/` at all, so a detached HEAD
    (or any other malformed git state) must not matter."""
    root = tmp_path / "clone"
    git_dir = root / ".git"
    git_dir.mkdir(parents=True)
    (git_dir / "HEAD").write_text("a" * 40 + "\n", encoding="utf-8")
    skew.write_engine_stamp(root, "sha:" + "1" * 40)

    token = skew.compute_client_token(root)
    assert isinstance(token, str) and token


def test_client_token_ignores_a_missing_git_dir_when_the_tree_is_stamped(tmp_path):
    root = tmp_path / "no-git-here"
    root.mkdir(parents=True)
    skew.write_engine_stamp(root, "sha:" + "1" * 40)

    token = skew.compute_client_token(root)
    assert isinstance(token, str) and token


@pytest.mark.skipif(
    git_setup.run(
        ["git", "--version"], capture_output=True, **no_console_creationflags()
    ).returncode
    != 0,
    reason="git not on PATH",
)
def test_client_token_raises_for_unstamped_clone_across_a_real_git_checkout(tmp_path):
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    git_setup.run(["git", "init", "--quiet", "--bare", str(origin)], **_GIT_SUBPROCESS_KWARGS, **no_console_passthrough_kwargs())
    git_setup.run(["git", "clone", "--quiet", str(origin), str(work)], **_GIT_SUBPROCESS_KWARGS, **no_console_passthrough_kwargs())

    env_args = [
        "-c", "user.email=test@example.com",
        "-c", "user.name=Test",
    ]
    (work / "f.txt").write_text("one\n", encoding="utf-8")
    git_setup.run(
        ["git", "-C", str(work)] + env_args + ["add", "f.txt"], **_GIT_SUBPROCESS_KWARGS, **no_console_passthrough_kwargs()
    )
    git_setup.run(
        ["git", "-C", str(work)] + env_args + ["commit", "--quiet", "-m", "init"],
        **_GIT_SUBPROCESS_KWARGS, **no_console_passthrough_kwargs(),
    )
    git_setup.run(
        ["git", "-C", str(work), "push", "--quiet", "origin", "HEAD:main"],
        **_GIT_SUBPROCESS_KWARGS, **no_console_passthrough_kwargs(),
    )
    git_setup.run(
        ["git", "-C", str(work), "checkout", "--quiet", "-b", "candidate"],
        **_GIT_SUBPROCESS_KWARGS, **no_console_passthrough_kwargs(),
    )
    git_setup.run(
        ["git", "-C", str(work), "push", "--quiet", "origin", "HEAD:candidate"],
        **_GIT_SUBPROCESS_KWARGS, **no_console_passthrough_kwargs(),
    )
    git_setup.run(
        ["git", "-C", str(work), "checkout", "--quiet", "-B", "main", "--track", "origin/main"],
        **_GIT_SUBPROCESS_KWARGS, **no_console_passthrough_kwargs(),
    )

    with pytest.raises(skew.UnstampedEngineRootError):
        skew.compute_client_token(work)
    time.sleep(0.01)

    checkout = git_setup.run(
        ["git", "-C", str(work), "checkout", "-B", "candidate", "--track", "origin/candidate"],
        capture_output=True,
        text=True,
        **no_console_creationflags(),
    )
    assert checkout.returncode == 0, checkout.stderr

    with pytest.raises(skew.UnstampedEngineRootError):
        skew.compute_client_token(work)


def test_server_boots_with_sha_and_hash(monkeypatch, tmp_path):
    monkeypatch.setattr(skew.engine_version, "resolve_engine_sha", lambda: "deadbeef")
    monkeypatch.setattr(lifecycle, "_compute_core_version", lambda: "hash-0")

    state = skew.ServerVersionState(tmp_path)

    assert state.server_sha == "deadbeef"
    assert state._boot_hash == "hash-0"


def test_is_skewed_false_when_client_token_matches_live_server_token(monkeypatch, tmp_path):
    root = tmp_path / "clone"
    _write_head_and_ref(root / ".git", "refs/heads/main", "a" * 40)
    skew.write_engine_stamp(root, "sha:" + "1" * 40)
    monkeypatch.setattr(skew.engine_version, "resolve_engine_sha", lambda: "deadbeef")
    monkeypatch.setattr(lifecycle, "_compute_core_version", lambda: "hash-0")

    state = skew.ServerVersionState(root)
    client_token = skew.compute_client_token(root)

    assert state.is_skewed(client_token) is False


def test_is_skewed_true_on_axis1_primary_mismatch(monkeypatch, tmp_path):
    root = tmp_path / "clone"
    _write_head_and_ref(root / ".git", "refs/heads/main", "a" * 40)
    skew.write_engine_stamp(root, "sha:" + "1" * 40)
    monkeypatch.setattr(skew.engine_version, "resolve_engine_sha", lambda: "deadbeef")
    monkeypatch.setattr(lifecycle, "_compute_core_version", lambda: "hash-0")

    state = skew.ServerVersionState(root)

    assert state.is_skewed("a-stale-client-token-from-before-a-checkout") is True


def test_is_token_skewed_reads_axis1_only_and_ignores_a_stale_source(monkeypatch, tmp_path):
    root = tmp_path / "clone"
    _write_head_and_ref(root / ".git", "refs/heads/main", "a" * 40)
    skew.write_engine_stamp(root, "sha:" + "1" * 40)
    monkeypatch.setattr(skew.engine_version, "resolve_engine_sha", lambda: "deadbeef")
    monkeypatch.setattr(lifecycle, "_compute_core_version", lambda: "hash-0")

    state = skew.ServerVersionState(root)
    state._source_stale = True

    assert state.is_token_skewed(skew.compute_client_token(root)) is False
    assert state.is_token_skewed("a-stale-client-token") is True
    assert state.is_skewed(skew.compute_client_token(root)) is True


def test_axis_attribution_records_both_axes_when_both_hold(monkeypatch, tmp_path):
    """THE ATTRIBUTION TRAP (agent-klabauter-22, 2026-08-26). `is_skewed` used
    to test axis 2 first and return early, so a count built on the deciding
    axis could never see axis 1 when both held -- under-reporting it BY
    CONSTRUCTION, in the exact case where a publish AND a local source edit
    coincide. Both axes are evaluated; both are reported."""
    root = tmp_path / "clone"
    _write_head_and_ref(root / ".git", "refs/heads/main", "a" * 40)
    skew.write_engine_stamp(root, "sha:" + "1" * 40)
    monkeypatch.setattr(skew.engine_version, "resolve_engine_sha", lambda: "deadbeef")
    monkeypatch.setattr(lifecycle, "_compute_core_version", lambda: "hash-0")

    state = skew.ServerVersionState(root)
    state._source_stale = True

    assert state.is_skewed("a-stale-client-token") is True
    assert state.last_skew_axes == (skew.SKEW_AXIS_SOURCE, skew.SKEW_AXIS_TOKEN)


def test_axis_attribution_names_the_single_axis_that_fired(monkeypatch, tmp_path):
    root = tmp_path / "clone"
    _write_head_and_ref(root / ".git", "refs/heads/main", "a" * 40)
    skew.write_engine_stamp(root, "sha:" + "1" * 40)
    monkeypatch.setattr(skew.engine_version, "resolve_engine_sha", lambda: "deadbeef")
    monkeypatch.setattr(lifecycle, "_compute_core_version", lambda: "hash-0")

    state = skew.ServerVersionState(root)
    current = skew.compute_client_token(root)

    assert state.is_skewed("a-stale-client-token") is True
    assert state.last_skew_axes == (skew.SKEW_AXIS_TOKEN,)

    state._source_stale = True
    assert state.is_skewed(current) is True
    assert state.last_skew_axes == (skew.SKEW_AXIS_SOURCE,)


def test_axis_attribution_is_empty_when_not_skewed(monkeypatch, tmp_path):
    root = tmp_path / "clone"
    _write_head_and_ref(root / ".git", "refs/heads/main", "a" * 40)
    skew.write_engine_stamp(root, "sha:" + "1" * 40)
    monkeypatch.setattr(skew.engine_version, "resolve_engine_sha", lambda: "deadbeef")
    monkeypatch.setattr(lifecycle, "_compute_core_version", lambda: "hash-0")

    state = skew.ServerVersionState(root)
    assert state.is_skewed(skew.compute_client_token(root)) is False
    assert state.last_skew_axes == ()


def test_is_skewed_true_on_axis2_secondary_staleness_via_dirty(monkeypatch, tmp_path):
    root = tmp_path / "clone"
    _write_head_and_ref(root / ".git", "refs/heads/main", "a" * 40)
    skew.write_engine_stamp(root, "sha:" + "1" * 40)
    monkeypatch.setattr(skew.engine_version, "resolve_engine_sha", lambda: "deadbeef")

    hashes = iter(["hash-0", "hash-1"])
    monkeypatch.setattr(lifecycle, "_compute_core_version", lambda: next(hashes))
    stamps = iter(["stamp-0", "stamp-1"])
    monkeypatch.setattr(skew, "_source_stamp", lambda pkg_dir: next(stamps))

    fake_now = [0.0]
    state = skew.ServerVersionState(root, clock=lambda: fake_now[0])
    client_token = skew.compute_client_token(root)
    assert state.is_skewed(client_token) is False

    fake_now[0] = skew._REFRESH_INTERVAL_SECS + 1.0
    assert state.is_skewed(client_token) is True


def test_axis2_does_not_rehash_when_the_stamp_is_unchanged(monkeypatch, tmp_path):
    root = tmp_path / "clone"
    _write_head_and_ref(root / ".git", "refs/heads/main", "a" * 40)
    skew.write_engine_stamp(root, "sha:" + "1" * 40)
    monkeypatch.setattr(skew.engine_version, "resolve_engine_sha", lambda: "deadbeef")
    hashes = iter(["hash-0"])
    monkeypatch.setattr(lifecycle, "_compute_core_version", lambda: next(hashes))
    monkeypatch.setattr(skew, "_source_stamp", lambda pkg_dir: "stamp-0")

    fake_now = [0.0]
    state = skew.ServerVersionState(root, clock=lambda: fake_now[0])
    client_token = skew.compute_client_token(root)

    fake_now[0] = skew._REFRESH_INTERVAL_SECS + 1.0
    assert state.is_skewed(client_token) is False
    assert state._source_stale is False


def test_axis2_refresh_throttled_to_interval(monkeypatch, tmp_path):
    root = tmp_path / "clone"
    _write_head_and_ref(root / ".git", "refs/heads/main", "a" * 40)
    skew.write_engine_stamp(root, "sha:" + "1" * 40)
    monkeypatch.setattr(skew.engine_version, "resolve_engine_sha", lambda: "deadbeef")
    monkeypatch.setattr(lifecycle, "_compute_core_version", lambda: "hash-0")

    calls = {"n": 0}

    def counting_stamp(pkg_dir):
        calls["n"] += 1
        return "stamp-0"

    monkeypatch.setattr(skew, "_source_stamp", counting_stamp)

    fake_now = [0.0]
    state = skew.ServerVersionState(root, clock=lambda: fake_now[0])
    calls["n"] = 0

    client_token = skew.compute_client_token(root)
    state.is_skewed(client_token)
    state.is_skewed(client_token)
    state.is_skewed(client_token)
    assert calls["n"] == 0

    fake_now[0] = skew._REFRESH_INTERVAL_SECS + 1.0
    state.is_skewed(client_token)
    assert calls["n"] == 1


def test_source_stale_is_sticky(monkeypatch, tmp_path):
    root = tmp_path / "clone"
    _write_head_and_ref(root / ".git", "refs/heads/main", "a" * 40)
    skew.write_engine_stamp(root, "sha:" + "1" * 40)
    monkeypatch.setattr(skew.engine_version, "resolve_engine_sha", lambda: "deadbeef")

    hashes = iter(["hash-0", "hash-1", "hash-0"])
    monkeypatch.setattr(lifecycle, "_compute_core_version", lambda: next(hashes))
    stamps = iter(["stamp-0", "stamp-1", "stamp-2"])
    monkeypatch.setattr(skew, "_source_stamp", lambda pkg_dir: next(stamps))

    fake_now = [0.0]
    state = skew.ServerVersionState(root, clock=lambda: fake_now[0])
    client_token = skew.compute_client_token(root)

    fake_now[0] += skew._REFRESH_INTERVAL_SECS + 1.0
    assert state.is_skewed(client_token) is True

    fake_now[0] += skew._REFRESH_INTERVAL_SECS + 1.0
    assert state.is_skewed(client_token) is True


# ---------------------------------------------------------------------------
# evict_on_skew -- THE INVERSION: close precedes drain, no idleness input
# ---------------------------------------------------------------------------


def test_evict_on_skew_orders_respond_close_drain():
    order = []

    skew.evict_on_skew(
        respond=lambda payload: order.append(("respond", payload)),
        close_listener=lambda: order.append(("close", None)),
        drain=lambda: order.append(("drain", None)),
        request_id=42,
        server_sha="deadbeef",
        client_token="tok-123",
    )

    assert [step for step, _ in order] == ["respond", "close", "drain"]

    respond_step, payload = order[0]
    assert payload["error"]["code"] == skew.ENGINE_SKEW
    assert payload["error"]["data"]["server_sha"] == "deadbeef"
    assert payload["error"]["data"]["client_token"] == "tok-123"
    assert payload["id"] == 42


def test_evict_on_skew_close_precedes_drain_even_if_drain_raises():
    order = []

    def failing_drain():
        order.append(("drain", None))
        raise RuntimeError("drain blew up")

    with pytest.raises(RuntimeError):
        skew.evict_on_skew(
            respond=lambda payload: order.append(("respond", payload)),
            close_listener=lambda: order.append(("close", None)),
            drain=failing_drain,
            request_id=1,
            server_sha=None,
            client_token="tok",
        )

    assert [step for step, _ in order] == ["respond", "close", "drain"]


def test_evict_on_skew_signature_carries_no_idleness_or_drain_flag_input():
    params = set(inspect.signature(skew.evict_on_skew).parameters)
    forbidden = {"idle", "idleness", "in_flight", "in_flight_count", "drain_flag", "is_draining"}
    assert not (params & forbidden)


def test_build_skew_response_shape():
    payload = skew.build_skew_response(7, "deadbeef", "tok-abc")
    assert payload == {
        "jsonrpc": "2.0",
        "id": 7,
        "error": {
            "code": -32002,
            "message": "engine skew: this warm server is running stale source",
            "data": {"server_sha": "deadbeef", "client_token": "tok-abc"},
        },
    }


def test_engine_skew_constant_matches_client_module():
    assert skew.ENGINE_SKEW == client.ENGINE_SKEW == -32002


# --- axis 2 is request-driven: stat stamp, no spawn ---------------------------


def test_a_bare_source_edit_leaves_the_server_running_until_a_request_asks(
    monkeypatch, tmp_path
):
    """Axis 2 is request-driven (DR-315 section 4): no method but `is_skewed`
    consults it, so an edit with no request arriving retires nothing, and the
    first `is_skewed` call after it reports SKEW_AXIS_SOURCE."""
    root = tmp_path / "clone"
    _write_head_and_ref(root / ".git", "refs/heads/main", "a" * 40)
    skew.write_engine_stamp(root, "sha:" + "1" * 40)
    monkeypatch.setattr(skew.engine_version, "resolve_engine_sha", lambda: "deadbeef")
    hashes = iter(["hash-0", "hash-1"])
    monkeypatch.setattr(lifecycle, "_compute_core_version", lambda: next(hashes))
    stamps = iter(["stamp-0", "stamp-1"])
    monkeypatch.setattr(skew, "_source_stamp", lambda pkg_dir: next(stamps))

    fake_now = [0.0]
    state = skew.ServerVersionState(root, clock=lambda: fake_now[0])
    fake_now[0] = skew._REFRESH_INTERVAL_SECS + 1.0
    assert state._source_stale is False

    assert state.is_skewed(skew.compute_client_token(root)) is True
    assert state.last_skew_axes == (skew.SKEW_AXIS_SOURCE,)


def _no_spawn(monkeypatch):
    from coordinator_core.git import run as git_run

    def boom(*a, **k):
        raise AssertionError("axis-2 refresh spawned a process")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(git_run, "run_git", boom)


def _make_pkg(tmp_path, names):
    pkg = tmp_path / "pkg"
    (pkg / "tests").mkdir(parents=True)
    for n in names:
        f = pkg / n
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x = 1\n", encoding="utf-8")
    (pkg / "tests" / "test_x.py").write_text("y = 1\n", encoding="utf-8")
    return pkg


def test_refresh_spawns_nothing_on_an_unchanged_and_a_changed_tree(monkeypatch, tmp_path):
    root = tmp_path / "clone"
    _write_head_and_ref(root / ".git", "refs/heads/main", "a" * 40)
    skew.write_engine_stamp(root, "sha:" + "1" * 40)
    monkeypatch.setattr(skew.engine_version, "resolve_engine_sha", lambda: "deadbeef")
    pkg = _make_pkg(tmp_path, ["a.py"])
    monkeypatch.setattr(skew, "_source_pkg_dir", lambda: pkg)
    hashes = iter(["hash-0", "hash-1"])
    monkeypatch.setattr(lifecycle, "_compute_core_version", lambda: next(hashes))

    fake_now = [0.0]
    state = skew.ServerVersionState(root, clock=lambda: fake_now[0])
    _no_spawn(monkeypatch)

    fake_now[0] += skew._REFRESH_INTERVAL_SECS + 1.0
    state.refresh()
    assert state._source_stale is False

    (pkg / "a.py").write_text("x = 22\n", encoding="utf-8")
    fake_now[0] += skew._REFRESH_INTERVAL_SECS + 1.0
    state.refresh()
    assert state._source_stale is True


def test_stamp_detects_a_deleted_and_an_added_file_that_leave_max_mtime_unchanged(tmp_path):
    pkg = _make_pkg(tmp_path, ["a.py", "b.py"])
    newest = pkg / "b.py"
    older = pkg / "a.py"
    os.utime(older, ns=(1_000_000_000, 1_000_000_000))
    os.utime(newest, ns=(2_000_000_000, 2_000_000_000))
    base = skew._source_stamp(pkg)

    older.unlink()
    assert skew._source_stamp(pkg) != base

    older.write_text("x = 1\n", encoding="utf-8")
    os.utime(older, ns=(1_000_000_000, 1_000_000_000))
    restored = skew._source_stamp(pkg)
    if os.name != "posix":
        assert restored == base

    extra = pkg / "c.py"
    extra.write_text("z = 1\n", encoding="utf-8")
    os.utime(extra, ns=(1_500_000_000, 1_500_000_000))
    assert skew._source_stamp(pkg) != restored


def test_stamp_ignores_tests_dir_and_non_python_files(tmp_path):
    pkg = _make_pkg(tmp_path, ["a.py"])
    base = skew._source_stamp(pkg)
    (pkg / "tests" / "test_x.py").write_text("changed = 1\n", encoding="utf-8")
    (pkg / "notes.txt").write_text("n\n", encoding="utf-8")
    assert skew._source_stamp(pkg) == base


def test_stamp_taken_before_the_boot_hash(monkeypatch, tmp_path):
    """An edit landing between the stamp and the hash must move the next
    stamp, so the stamp is read first."""
    root = tmp_path / "clone"
    _write_head_and_ref(root / ".git", "refs/heads/main", "a" * 40)
    skew.write_engine_stamp(root, "sha:" + "1" * 40)
    monkeypatch.setattr(skew.engine_version, "resolve_engine_sha", lambda: "deadbeef")
    order = []
    monkeypatch.setattr(skew, "_source_stamp", lambda d: order.append("stamp") or "s")
    monkeypatch.setattr(lifecycle, "_compute_core_version", lambda: order.append("hash") or "h")
    skew.ServerVersionState(root)
    assert order == ["stamp", "hash"]
