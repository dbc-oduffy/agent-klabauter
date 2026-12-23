"""
test_machine_resolver.py — pytest coverage for coordinator_core.machine_resolver.

Port of: coordinator-daily-branch.sh (DoE 2fbe0e77, 2026-07-19)
Bash-parity fixture backlink: Port of: test-coordinator-daily-branch.sh
  (DoE 2fbe0e77, 2026-07-19) (AC-1 always-lowercase; AC1-AC3 env/registry/hostname precedence; AC9a
  cs_compute_machine_live performs no registry read) — mirrors
  test_daily_branch.py's sanitize_slug bash-parity table pattern.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core import machine_local_spawn
from coordinator_core import machine_resolver as mr

# Spawns a real external process; runs at cadence gates, not per-commit.
# Spawn ratchet: coordinator_core/tests/test_no_new_spawning_tests.py
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

# The subprocess test below spawns a fresh interpreter that imports
# coordinator_core. That child inherits cwd but NOT pytest's rootdir sys.path
# insertion, so it can only resolve the package when cwd is (or is under) the
# repo root -- from any other cwd it dies with ModuleNotFoundError before it
# can write anything to stdout. Pinning cwd to the repo root derived from this
# file's own path makes the subprocess resolvable regardless of the invoking
# shell's cwd.
_REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Every test starts with a clean slate for every env var this module reads,
    and a clean process-lifetime `git config user.email` cache (added for
    `compute_contributor()`'s fallback rung) — otherwise a prior test's stubbed
    email leaks into a later test via the module-global lru_cache."""
    for key in (
        "COORDINATOR_MACHINE",
        "COORDINATOR_CONTRIBUTOR",
        "COORDINATOR_BRANCH_OWNER",
        "MACHINE_LOCAL_COORDINATOR_BRANCH_OWNER",
        "COMPUTERNAME",
        "HOSTNAME",
        "MACHINE_LOCAL_REGISTRY_DIR",
        "MACHINE_LOCAL_COORDINATOR_MACHINE_SLUG",
        "MACHINE_LOCAL_COORDINATOR_CONTRIBUTOR_SLUG",
    ):
        monkeypatch.delenv(key, raising=False)
    mr.reset_git_user_email_cache()
    yield
    mr.reset_git_user_email_cache()


@pytest.fixture(autouse=True)
def _spawn_limits_clear_of_box_load(monkeypatch):
    """Real ``machine-local`` writes here test write behaviour, so a loaded box must not fail them
    on the production kill ceiling or the in-flight slot wait."""
    real_run = machine_local_spawn._run
    monkeypatch.setattr(machine_local_spawn, "_run", lambda argv, timeout, env=None: real_run(argv, 60.0, env))
    monkeypatch.setattr(machine_local_spawn, "ML_WAIT_TIMEOUT_S", 60.0)


def _write_registry(tmp_path, filename, key, value):
    reg_dir = tmp_path / "machine-local"
    reg_dir.mkdir(parents=True, exist_ok=True)
    path = reg_dir / filename
    existing = path.read_text() if path.exists() else ""
    path.write_text(existing + f'\n"{key}" = "{value}"\n')
    return reg_dir


# --- AC-1: always lowercase (bash-parity) -------------------------------------


@pytest.mark.parametrize(
    "env_key,raw,expected",
    [
        ("COMPUTERNAME", "MACHINE-A", "machine-a"),
        ("COMPUTERNAME", "Machine-a", "machine-a"),
        ("COORDINATOR_MACHINE", "MyMachine", "mymachine"),
        ("COORDINATOR_MACHINE", "WORKSTATION", "workstation"),
    ],
)
def test_compute_machine_always_lowercase(monkeypatch, tmp_path, env_key, raw, expected):
    # Empty (real, unpopulated) registry dir — isolates from this machine's
    # actual machine-local registry so a COMPUTERNAME-only case isn't shadowed
    # by a real coordinator.machine_slug entry (registry outranks COMPUTERNAME).
    reg_dir = tmp_path / "machine-local"
    reg_dir.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    monkeypatch.setenv(env_key, raw)
    assert mr.compute_machine() == expected


@pytest.mark.parametrize(
    "env_key,raw,expected",
    [
        ("COMPUTERNAME", "MACHINE-A", "machine-a"),
        ("COORDINATOR_MACHINE", "MyMachine", "mymachine"),
    ],
)
def test_compute_machine_live_always_lowercase(monkeypatch, env_key, raw, expected):
    monkeypatch.setenv(env_key, raw)
    assert mr.compute_machine_live() == expected


# --- compute_owner: env > registry > OS login > "unknown" ----------------------


def _empty_registry(monkeypatch, tmp_path):
    reg_dir = tmp_path / "machine-local"
    reg_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    return reg_dir


def test_compute_owner_env_wins_and_is_sanitized(monkeypatch, tmp_path):
    _empty_registry(monkeypatch, tmp_path)
    monkeypatch.setenv("COORDINATOR_BRANCH_OWNER", "Alice Smith")
    assert mr.compute_owner() == "alice-smith"


def test_compute_owner_env_beats_registry(monkeypatch, tmp_path):
    reg_dir = _write_registry(tmp_path, "registry.toml", "coordinator.branch_owner", "regowner")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    monkeypatch.setenv("COORDINATOR_BRANCH_OWNER", "envowner")
    assert mr.compute_owner() == "envowner"


def test_compute_owner_registry_beats_login(monkeypatch, tmp_path):
    reg_dir = _write_registry(tmp_path, "registry.toml", "coordinator.branch_owner", "regowner")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    monkeypatch.setattr("getpass.getuser", lambda: "loginuser")
    assert mr.compute_owner() == "regowner"


def test_compute_owner_falls_back_to_login(monkeypatch, tmp_path):
    _empty_registry(monkeypatch, tmp_path)
    monkeypatch.setattr("getpass.getuser", lambda: "Login.User")
    assert mr.compute_owner() == "login-user"


def test_compute_owner_unknown_when_login_unavailable(monkeypatch, tmp_path):
    _empty_registry(monkeypatch, tmp_path)

    def _boom():
        raise OSError("no login")

    monkeypatch.setattr("getpass.getuser", _boom)
    assert mr.compute_owner() == "unknown"


@pytest.mark.parametrize("bad", ["origin", "main", "ORIGIN", "!!!"])
def test_compute_owner_never_mints_reserved_or_empty(monkeypatch, tmp_path, bad):
    _empty_registry(monkeypatch, tmp_path)
    monkeypatch.setenv("COORDINATOR_BRANCH_OWNER", bad)
    monkeypatch.setattr("getpass.getuser", lambda: "loginuser")
    assert mr.compute_owner() == "loginuser"


def test_compute_owner_all_sources_reserved_is_unknown(monkeypatch, tmp_path):
    _empty_registry(monkeypatch, tmp_path)
    monkeypatch.setenv("COORDINATOR_BRANCH_OWNER", "origin")
    monkeypatch.setattr("getpass.getuser", lambda: "main")
    assert mr.compute_owner() == "unknown"


# --- AC1/AC2/AC3: env > registry > hostname precedence ------------------------


def test_ac1_registry_beats_hostname(monkeypatch, tmp_path):
    reg_dir = _write_registry(tmp_path, "registry.toml", "coordinator.machine_slug", "regslug")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    assert mr.compute_machine() == "regslug"


def test_ac2_env_beats_registry(monkeypatch, tmp_path):
    reg_dir = _write_registry(tmp_path, "registry.toml", "coordinator.machine_slug", "regslug")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    monkeypatch.setenv("COORDINATOR_MACHINE", "envslug")
    assert mr.compute_machine() == "envslug"


def test_ac3a_registry_local_beats_registry_tracked(monkeypatch, tmp_path):
    reg_dir = _write_registry(tmp_path, "registry.toml", "coordinator.machine_slug", "trackedslug")
    _write_registry(tmp_path, "registry.local.toml", "coordinator.machine_slug", "localslug")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    assert mr.compute_machine() == "localslug"


def test_ac3b_registry_absent_falls_to_hostname(monkeypatch, tmp_path):
    reg_dir = tmp_path / "machine-local"
    reg_dir.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    resolved = mr.compute_machine()
    live = mr.compute_machine_live()
    assert resolved
    assert resolved == live


def test_ac9a_live_performs_no_registry_read(monkeypatch, tmp_path):
    # Registry present with a distinguishable value — live must never see it.
    reg_dir = _write_registry(tmp_path, "registry.toml", "coordinator.machine_slug", "regslug")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    assert mr.compute_machine_live() != "regslug"


def test_empty_registry_value_falls_through(monkeypatch, tmp_path):
    reg_dir = _write_registry(tmp_path, "registry.toml", "coordinator.machine_slug", "")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    monkeypatch.setenv("COMPUTERNAME", "Fallback")
    assert mr.compute_machine() == "fallback"


def test_machine_local_env_override_beats_registry_file(monkeypatch, tmp_path):
    reg_dir = _write_registry(tmp_path, "registry.toml", "coordinator.machine_slug", "regslug")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_MACHINE_SLUG", "envoverride")
    assert mr.compute_machine() == "envoverride"


def test_all_resolution_rungs_absent_returns_unknown(monkeypatch, tmp_path):
    reg_dir = tmp_path / "machine-local"
    reg_dir.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    monkeypatch.setattr(mr, "_hostname_short", lambda: None)
    monkeypatch.setenv("HOSTNAME", "")
    assert mr.compute_machine() == "unknown"
    assert mr.compute_machine_live() == "unknown"


def test_resolve_research_target_falls_back_to_repos_registry(monkeypatch, tmp_path):
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    research = tmp_path / "research"
    research.mkdir()
    (tmp_path / "registry.toml").write_text(
        '[repos]\nmy-repo = "/x/my-repo"\nempty = ""\n'
        f'[external_workspaces.research_my-repo]\npath = "{research.as_posix()}"\n',
        encoding="utf-8",
    )
    assert mr.registered_repo_path("my-repo") == "/x/my-repo"
    assert mr.registered_repo_path("empty") is None
    assert mr.registered_repo_path("absent") is None
    assert mr.resolve_research_target("absent") is None
    assert mr.resolve_research_target("my-repo") == research.resolve().as_posix()
    (tmp_path / "registry.toml").write_text('[repos]\nmy-repo = "/x/my-repo"\n', encoding="utf-8")
    assert mr.resolve_research_target("my-repo") == "/x/my-repo"


# --- require_key: typed refusal on a missing settings-home key ---------------


def test_registry_get_reads_concern_local_file_above_registry(monkeypatch, tmp_path):
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    monkeypatch.delenv("MACHINE_LOCAL_EXAMPLE_RETRIEVAL_REPO_PYTHON", raising=False)
    (tmp_path / "registry.toml").write_text(
        'concerns = ["example_retrieval_repo"]\n[example_retrieval_repo]\npython = "shadowed"\n', encoding="utf-8"
    )
    (tmp_path / "example_retrieval_repo.local.toml").write_text(
        "[example_retrieval_repo]\npython = '/usr/bin/py'\n", encoding="utf-8"
    )
    assert mr.registry_get("example_retrieval_repo.python") == "/usr/bin/py"
    (tmp_path / "example_retrieval_repo.local.toml").unlink()
    assert mr.registry_get("example_retrieval_repo.python") is None


def test_require_key_missing_raises_naming_key(monkeypatch, tmp_path):
    reg_dir = tmp_path / "machine-local"
    reg_dir.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    with pytest.raises(mr.SettingsKeyMissing) as exc:
        mr.require_key("paths.nope")
    assert exc.value.key == "paths.nope"
    assert exc.value.code == "settings-key-missing"
    assert "paths.nope" in str(exc.value)
    assert "machine-local set paths.nope" in str(exc.value)


def test_require_key_empty_value_is_a_miss(monkeypatch, tmp_path):
    reg_dir = _write_registry(tmp_path, "registry.toml", "paths.empty", "")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    with pytest.raises(mr.SettingsKeyMissing):
        mr.require_key("paths.empty")


def test_require_key_hit_matches_registry_get(monkeypatch, tmp_path):
    reg_dir = _write_registry(tmp_path, "registry.toml", "paths.data", "somewhere")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    assert mr.require_key("paths.data") == "somewhere"
    assert mr.require_key("paths.data") == mr.registry_get("paths.data")


def test_require_key_env_override_hit(monkeypatch, tmp_path):
    reg_dir = tmp_path / "machine-local"
    reg_dir.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_DATA", "fromenv")
    assert mr.require_key("paths.data") == "fromenv"


# --- Contributor: env > registry > live(git email) > "unknown" ---------------


def _stub_git_email(monkeypatch, email: str, rc: int = 0):
    def _fake_run(args, **kwargs):
        return subprocess.CompletedProcess(args, rc, stdout=email, stderr="")

    monkeypatch.setattr(mr.subprocess, "run", _fake_run)


def test_contributor_registry_beats_live(monkeypatch, tmp_path):
    reg_dir = _write_registry(tmp_path, "registry.toml", "coordinator.contributor_slug", "regcontrib")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    _stub_git_email(monkeypatch, "someone@example.com\n")
    assert mr.compute_contributor() == "regcontrib"


def test_contributor_env_beats_registry(monkeypatch, tmp_path):
    reg_dir = _write_registry(tmp_path, "registry.toml", "coordinator.contributor_slug", "regcontrib")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    monkeypatch.setenv("COORDINATOR_CONTRIBUTOR", "EnvContrib")
    assert mr.compute_contributor() == "envcontrib"


def test_contributor_falls_to_live_when_registry_absent(monkeypatch, tmp_path):
    reg_dir = tmp_path / "machine-local"
    reg_dir.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    _stub_git_email(monkeypatch, "Dónal.example-operator@example.com\n")
    assert mr.compute_contributor() == mr.compute_contributor_live()


def test_contributor_live_drops_domain_and_sanitizes(monkeypatch):
    _stub_git_email(monkeypatch, "First.Last+tag@example.com\n")
    assert mr.compute_contributor_live() == "first-last-tag"


def test_contributor_live_no_at_passes_through_sanitized(monkeypatch):
    _stub_git_email(monkeypatch, "not-an-email\n")
    assert mr.compute_contributor_live() == "not-an-email"


def test_contributor_live_no_git_config_returns_unknown(monkeypatch):
    _stub_git_email(monkeypatch, "", rc=1)
    assert mr.compute_contributor_live() == "unknown"


def test_contributor_live_env_override(monkeypatch):
    monkeypatch.setenv("COORDINATOR_CONTRIBUTOR", "EnvLive")
    assert mr.compute_contributor_live() == "envlive"


def test_contributor_live_missing_git_binary(monkeypatch):
    def _raise(*args, **kwargs):
        raise OSError("git not found")

    monkeypatch.setattr(mr.subprocess, "run", _raise)
    assert mr.compute_contributor_live() == "unknown"


# --- Process-lifetime cache on the fallback rung -------------------------------


def test_compute_contributor_caches_spawn_across_calls(monkeypatch, tmp_path):
    reg_dir = tmp_path / "machine-local"
    reg_dir.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))

    call_count = {"n": 0}

    def _fake_run(args, **kwargs):
        call_count["n"] += 1
        return subprocess.CompletedProcess(args, 0, stdout="cached@example.com\n", stderr="")

    monkeypatch.setattr(mr.subprocess, "run", _fake_run)

    # ONE spawn lands across both calls: `git config user.email`, cached on
    # the resolved repo root.
    #
    # It was two until 2026-08-16 (chunk C5,
    # docs/plans/2026-08-16-a-process-per-predicate.md): repo-root resolution
    # used to spawn `git rev-parse --show-toplevel` on the first call.
    # `coordinator_core._repo_root_probe` now delegates to
    # `coordinator_core.git.repo_root.show_toplevel`, which walks the parent
    # chain for a `.git` entry and spawns only when the walk finds none — so
    # in a real worktree that spawn is gone entirely rather than merely
    # memoized. (The earlier 2026-08-16 P2 fix memoized the probe so a cache
    # HIT would stop re-paying the spawn; walking removes the spawn from the
    # MISS path too, which is the fix that one was approximating.)
    #
    # This assertion counts spawns to prove a cache holds, not to require
    # that a spawn happen — it drops with the spawn count rather than
    # pinning it.
    assert mr.compute_contributor() == "cached"
    assert mr.compute_contributor() == "cached"
    assert call_count["n"] == 1


def test_contributor_live_bypasses_cache_and_observes_live_reality(monkeypatch, tmp_path):
    """The stored/cached value and live reality DIFFER — compute_contributor()
    (registry absent) populates the process cache with the FIRST stubbed
    email; the git identity then changes underneath it (simulating a mid-
    session `git config user.email` edit). compute_contributor_live() must
    return the NEW value, never the stale cached one — proving the `_live`
    contract (bypass cached/registry state, observe current reality) holds
    even with the fallback-rung cache in place."""
    reg_dir = tmp_path / "machine-local"
    reg_dir.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))

    # Pin the repo-root resolution so only the email value varies below —
    # otherwise the stubbed `subprocess.run` fake (which answers every
    # spawn, including the rev-parse repo-root probe) would resolve a
    # DIFFERENT cache key each time the stubbed email changes, defeating
    # the very cache-hit behaviour this test is proving.
    monkeypatch.setattr(mr, "_resolve_repo_root", lambda: "/fixture/repo")

    _stub_git_email(monkeypatch, "stale@example.com\n")
    assert mr.compute_contributor() == "stale"  # populates the cache

    _stub_git_email(monkeypatch, "fresh@example.com\n")
    # Cached, non-live resolver still serves the stale cached value...
    assert mr.compute_contributor() == "stale"
    # ...but the _live variant observes the new reality directly.
    assert mr.compute_contributor_live() == "fresh"


def test_reset_git_user_email_cache_clears_stale_value(monkeypatch, tmp_path):
    reg_dir = tmp_path / "machine-local"
    reg_dir.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))

    _stub_git_email(monkeypatch, "first@example.com\n")
    assert mr.compute_contributor() == "first"

    _stub_git_email(monkeypatch, "second@example.com\n")
    mr.reset_git_user_email_cache()
    assert mr.compute_contributor() == "second"


def test_git_user_email_cache_is_keyed_on_repo_root_not_collided(monkeypatch, tmp_path):
    """C7: the old ``lru_cache(maxsize=1)`` zero-arg cache was a missing-key
    COLLISION under a process serving two different repos — the first
    repo's resolved email leaked into the second repo's resolution. Stub
    ``_resolve_repo_root`` to return two distinct roots across two calls
    (simulating a warm process's cwd changing between requests) with two
    distinct emails; each root must resolve and cache its OWN value, never
    the other's."""
    reg_dir = tmp_path / "machine-local"
    reg_dir.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))

    roots = iter(["/repo/one", "/repo/two"])
    monkeypatch.setattr(mr, "_resolve_repo_root", lambda: next(roots))

    emails = {"/repo/one": "alice@example.com\n", "/repo/two": "bob@example.com\n"}

    def _fake_run(args, **kwargs):
        cwd = kwargs.get("cwd")
        return subprocess.CompletedProcess(args, 0, stdout=emails[cwd], stderr="")

    monkeypatch.setattr(mr.subprocess, "run", _fake_run)

    assert mr.compute_contributor() == "alice"
    assert mr.compute_contributor() == "bob"


def test_git_user_email_uncached_passes_cwd_through(monkeypatch):
    captured = {}

    def _fake_run(args, **kwargs):
        captured["cwd"] = kwargs.get("cwd")
        return subprocess.CompletedProcess(args, 0, stdout="x@example.com\n", stderr="")

    monkeypatch.setattr(mr.subprocess, "run", _fake_run)
    mr._git_user_email_uncached(cwd="/some/repo")
    assert captured["cwd"] == "/some/repo"


def test_git_user_email_cache_does_not_memoize_failure(monkeypatch, tmp_path):
    reg_dir = tmp_path / "machine-local"
    reg_dir.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))

    _stub_git_email(monkeypatch, "", rc=1)
    assert mr.compute_contributor() == "unknown"

    _stub_git_email(monkeypatch, "recovered@example.com\n")
    assert mr.compute_contributor() == "recovered"


# --- Regression: machine_resolver <-> coordinator_core.ops import cycle ------
#
# 2026-07-22: a module-level `from coordinator_core.ops.emit._slug import
# machine_slug` in this module raced coordinator_core.ops's eager op-module
# import (which transitively imports this module's own registry_get, via
# content_root). Whichever of {this module, coordinator_core.ops} a
# process imported FIRST left the other partially initialized. This only
# reproduces in a genuinely fresh interpreter — pytest's own collection
# already has both modules in sys.modules by the time any in-process test
# runs — so this test spawns a subprocess importing ONLY this module, the
# exact ordering that triggered the cycle.


def test_fresh_process_import_does_not_trigger_ops_eager_import_cycle():
    result = subprocess.run(
        [sys.executable, "-c", "import coordinator_core.machine_resolver"],
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        cwd=_REPO_ROOT,
    )
    assert result.returncode == 0, result.stderr
    assert "FAILED to import" not in result.stderr
    assert "circular import" not in result.stderr


# ---------------------------------------------------------------------------
# registry_set — the in-process registry writer restored by
# coordinator_core.install.first_run._seed_machine_local_registry after the
# 2026-08-14 deletion (3bd2738f4) of the `machine-local` CLI forwarder it
# used to shell out to. See registry_set's own docstring for the write
# contract this exercises.
# ---------------------------------------------------------------------------


def test_registry_set_creates_file_and_writes_flat_key(monkeypatch, tmp_path):
    reg_dir = tmp_path / "reg"
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))

    mr.registry_set("repos.agent_klabauter", "/srv/agent-klabauter")

    target = reg_dir / "registry.local.toml"
    assert target.is_file()
    content = target.read_text(encoding="utf-8")
    assert "\"repos.agent_klabauter\" = '/srv/agent-klabauter'" in content
    assert mr.registry_get("repos.agent_klabauter") == "/srv/agent-klabauter"


def test_registry_set_appends_to_existing_file_preserving_other_keys(monkeypatch, tmp_path):
    reg_dir = tmp_path / "reg"
    reg_dir.mkdir(parents=True)
    (reg_dir / "registry.local.toml").write_text(
        "schema = 1\n\"repos.content_root\" = '/srv/content-root'\n", encoding="utf-8"
    )
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))

    mr.registry_set("repos.agent_klabauter", "/srv/agent-klabauter")

    assert mr.registry_get("repos.content_root") == "/srv/content-root"
    assert mr.registry_get("repos.agent_klabauter") == "/srv/agent-klabauter"


def test_registry_set_replaces_existing_key_in_place(monkeypatch, tmp_path):
    reg_dir = tmp_path / "reg"
    reg_dir.mkdir(parents=True)
    (reg_dir / "registry.local.toml").write_text(
        "schema = 1\n\"repos.agent_klabauter\" = '/old/path'\n\"repos.content_root\" = '/srv/content-root'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))

    mr.registry_set("repos.agent_klabauter", "/new/path")

    content = (reg_dir / "registry.local.toml").read_text(encoding="utf-8")
    assert content.count('"repos.agent_klabauter"') == 1
    assert mr.registry_get("repos.agent_klabauter") == "/new/path"
    assert mr.registry_get("repos.content_root") == "/srv/content-root"


def test_registry_set_same_value_is_a_true_noop(monkeypatch, tmp_path):
    """Idempotent: writing the same key/value twice performs no second file
    write (the journal contract needs to distinguish a genuine mutation from
    a no-op)."""
    reg_dir = tmp_path / "reg"
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))

    mr.registry_set("repos.agent_klabauter", "/srv/agent-klabauter")
    target = reg_dir / "registry.local.toml"
    mtime_before = target.stat().st_mtime_ns

    mr.registry_set("repos.agent_klabauter", "/srv/agent-klabauter")
    mtime_after = target.stat().st_mtime_ns

    assert mtime_before == mtime_after


def test_registry_set_refuses_value_with_single_quote(monkeypatch, tmp_path):
    reg_dir = tmp_path / "reg"
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))

    with pytest.raises(ValueError):
        mr.registry_set("repos.weird", "it's/a/path")

    assert not (reg_dir / "registry.local.toml").exists()


def test_registry_set_writes_root_key_above_a_trailing_table(monkeypatch, tmp_path):
    """2026-09-12: a file ending in a `[table]` must not swallow an appended
    root key. Six `p4.*` workspace keys landed under
    `[plugin.mirrors.project-rag]` this way and never resolved at root."""
    reg_dir = tmp_path / "reg"
    reg_dir.mkdir(parents=True)
    (reg_dir / "registry.local.toml").write_text(
        "schema = 1\n\"repos.content_root\" = '/srv/content-root'\n\n"
        "[plugin.mirrors.project-rag]\npath = '/srv/rag-mirror'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))

    mr.registry_set("p4.example-studio/sample-game.repo_root", "/srv/sample-game")

    flat = mr.merged_flat_registry()
    assert flat["p4.example-studio/sample-game.repo_root"] == "/srv/sample-game"
    assert flat["plugin.mirrors.project-rag.path"] == "/srv/rag-mirror"
    assert flat["repos.content_root"] == "/srv/content-root"
    assert not any(k.startswith("plugin.mirrors.project-rag.p4.") for k in flat)


def test_registry_set_migrates_a_key_already_trapped_under_a_table(monkeypatch, tmp_path):
    """A key an earlier write scoped into a table is moved to root on the next
    write of that key, not re-written in its trapped position -- including a
    re-register with the SAME value, which must not no-op on a key that does
    not resolve."""
    reg_dir = tmp_path / "reg"
    reg_dir.mkdir(parents=True)
    (reg_dir / "registry.local.toml").write_text(
        "schema = 1\n\n[plugin.mirrors.project-rag]\npath = '/srv/rag-mirror'\n"
        "\"p4.ws.repo_root\" = 'E:/dev/ws'  # set 2026-09-12T19:39:13Z\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))

    mr.registry_set("p4.ws.repo_root", "E:/dev/ws")

    content = (reg_dir / "registry.local.toml").read_text(encoding="utf-8")
    assert content.count('"p4.ws.repo_root"') == 1
    flat = mr.merged_flat_registry()
    assert flat["p4.ws.repo_root"] == "E:/dev/ws"
    assert "plugin.mirrors.project-rag.p4.ws.repo_root" not in flat
    assert flat["plugin.mirrors.project-rag.path"] == "/srv/rag-mirror"


def test_registry_set_to_a_file_with_no_table_still_appends(monkeypatch, tmp_path):
    reg_dir = tmp_path / "reg"
    reg_dir.mkdir(parents=True)
    (reg_dir / "registry.local.toml").write_text("schema = 1", encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))

    mr.registry_set("repos.agent_klabauter", "/srv/agent-klabauter")

    assert mr.registry_get("repos.agent_klabauter") == "/srv/agent-klabauter"
    assert (reg_dir / "registry.local.toml").read_text(encoding="utf-8").startswith("schema = 1")


# ---------------------------------------------------------------------------
# A box storing only the pre-rename content-root key resolves nothing: no fallback, no retirement
# ---------------------------------------------------------------------------

_OLD_KEY = "repos." + "doe" + "_claude"


def test_a_box_storing_only_the_old_key_resolves_nothing(monkeypatch, tmp_path):
    reg = tmp_path / "reg"
    reg.mkdir()
    (reg / "registry.local.toml").write_text(f"\"{_OLD_KEY}\" = '/old/clone'\n", encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))

    assert mr.registry_get("repos.content_root") is None
    assert mr.registry_get(_OLD_KEY) == "/old/clone"


def test_setting_content_root_leaves_an_old_key_line_alone(monkeypatch, tmp_path):
    reg = tmp_path / "reg"
    reg.mkdir()
    (reg / "registry.local.toml").write_text(f"\"{_OLD_KEY}\" = '/old/clone'\n", encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))

    mr.registry_set("repos.content_root", "/old/clone")

    text = (reg / "registry.local.toml").read_text(encoding="utf-8")
    assert f'"{_OLD_KEY}"' in text and '"repos.content_root"' in text


def test_only_the_content_root_key_maps_to_the_central_identity(monkeypatch):
    monkeypatch.setattr(mr, "_identity_central_canonical_id", lambda: "central-sentinel-em")
    assert mr.repo_key_to_em_id("repos.content_root") == "central-sentinel-em"
    assert mr.repo_key_to_em_id(_OLD_KEY) != "central-sentinel-em"


def test_em_id_for_root_reads_only_the_content_root_key(monkeypatch, tmp_path):
    monkeypatch.setattr(mr, "_identity_central_canonical_id", lambda: "central-sentinel-em")
    root = tmp_path / "clone"
    root.mkdir()
    assert mr.em_id_for_root(str(root), {"repos.content_root": str(root)}) == "central-sentinel-em"
    assert mr.em_id_for_root(str(root), {_OLD_KEY: str(root)}) != "central-sentinel-em"


# --- registry reads/writes survive a concurrent holder (machine-local replace) -


def test_registry_reads_and_set_route_through_read_bytes_shared(monkeypatch, tmp_path):
    reg = tmp_path / "reg"
    reg.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    target = reg / "registry.local.toml"
    target.write_text("\"repos.a\" = '/a'\n", encoding="utf-8")

    calls = []
    real = mr.read_bytes_shared

    def recording(path):
        calls.append(Path(path).name)
        return real(path)

    monkeypatch.setattr(mr, "read_bytes_shared", recording)

    assert mr._load_toml(target) == {"repos.a": "/a"}
    assert mr._read_registry_file_strict(target) == {"repos.a": "/a"}
    seen = len(calls)
    assert seen == 2
    mr.registry_set("repos.b", "/b")
    assert len(calls) > seen
    assert set(calls) == {"registry.local.toml"}
    assert mr.registry_get("repos.b") == "/b"


@pytest.mark.skipif(sys.platform != "win32", reason="FILE_SHARE_DELETE holder is Windows-only")
def test_registry_set_lands_first_try_while_a_shared_reader_holds_the_file(monkeypatch, tmp_path):
    import _winapi

    from coordinator_core import atomic_replace

    reg = tmp_path / "reg"
    reg.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    target = reg / "registry.local.toml"
    target.write_text("\"repos.a\" = '/a'\n", encoding="utf-8")

    def no_sleep(_s):
        raise AssertionError("registry_set retried instead of landing first try")

    monkeypatch.setattr(atomic_replace.time, "sleep", no_sleep)

    # GENERIC_READ, FILE_SHARE_READ|WRITE|DELETE, OPEN_EXISTING: read_bytes_shared's shape.
    handle = _winapi.CreateFile(str(target), 0x80000000, 0x7, 0, 3, 0, 0)
    try:
        mr.registry_set("repos.b", "/b")
    finally:
        _winapi.CloseHandle(handle)

    assert mr.registry_get("repos.b") == "/b"
    assert mr.registry_get("repos.a") == "/a"


# --- canonical-first, per-key legacy fallback under a legacy-home environment ---


def _legacy_home_env(monkeypatch, tmp_path):
    base = tmp_path / "home"
    canonical = base / ".agent-coordinator-settings" / "machine-local"
    legacy = base / ".coordinator-claude-settings" / "machine-local"
    canonical.mkdir(parents=True)
    legacy.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HOME", str(base))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(legacy.parent))
    monkeypatch.delenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", raising=False)
    return canonical, legacy


def test_registry_get_legacy_home_env_resolves_key_only_in_canonical(monkeypatch, tmp_path):
    canonical, legacy = _legacy_home_env(monkeypatch, tmp_path)
    (canonical / "registry.local.toml").write_text('"paths.scratch_root" = "/canon/scratch"\n', encoding="utf-8")
    assert mr.registry_get("paths.scratch_root") == "/canon/scratch"
    assert [str(d) for d in mr.registry_dirs_checked()] == [str(canonical), str(legacy)]


def test_registry_get_resolves_key_only_in_legacy(monkeypatch, tmp_path):
    canonical, legacy = _legacy_home_env(monkeypatch, tmp_path)
    (legacy / "registry.local.toml").write_text('"paths.scratch_root" = "/legacy/scratch"\n', encoding="utf-8")
    assert mr.registry_get("paths.scratch_root") == "/legacy/scratch"


def test_registry_get_canonical_beats_legacy_when_both_set(monkeypatch, tmp_path):
    canonical, legacy = _legacy_home_env(monkeypatch, tmp_path)
    (canonical / "registry.local.toml").write_text('"paths.scratch_root" = "/canon"\n', encoding="utf-8")
    (legacy / "registry.local.toml").write_text('"paths.scratch_root" = "/legacy"\n', encoding="utf-8")
    assert mr.registry_get("paths.scratch_root") == "/canon"


def test_registry_get_key_in_neither_is_none_and_both_dirs_are_checked(monkeypatch, tmp_path):
    canonical, legacy = _legacy_home_env(monkeypatch, tmp_path)
    assert mr.registry_get("paths.scratch_root") is None
    assert {str(canonical), str(legacy)} <= {str(d) for d in mr.registry_dirs_checked()}


def test_registry_dir_override_is_the_only_dir_checked(monkeypatch, tmp_path):
    _legacy_home_env(monkeypatch, tmp_path)
    only = tmp_path / "only"
    only.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(only))
    assert mr.registry_dirs_checked() == [only]


def test_registry_get_reads_the_passed_environ_not_os_environ(monkeypatch, tmp_path):
    _empty_registry(monkeypatch, tmp_path)
    monkeypatch.setenv("MACHINE_LOCAL_REPOS_CONTENT_ROOT", "/ambient/doe")
    assert mr.registry_get("repos.content_root") == "/ambient/doe"
    assert mr.registry_get("repos.content_root", environ={"MACHINE_LOCAL_REPOS_CONTENT_ROOT": "/child/doe"}) == "/child/doe"
    assert mr.registry_get("repos.content_root", environ={}) is None
    assert mr.registry_get("repos.content_root", environ={"MACHINE_LOCAL_REPOS_CONTENT_ROOT": ""}) is None


def _real_ml_cli():
    import sys as _sys

    return [_sys.executable, str(Path(__file__).resolve().parents[1] / "coordinator" / "templates" / "bin" / "_machine_local.py")]


def test_registry_set_racing_a_concurrent_machine_local_set_keeps_both_keys(monkeypatch, tmp_path):
    from coordinator_core import machine_local_spawn

    reg_dir = tmp_path / "reg"
    reg_dir.mkdir()
    (reg_dir / "registry.local.toml").write_text("schema = 1\n\"repos.a\" = '/a'\n", encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    real_run = machine_local_spawn.run_bounded
    raced = []

    def racing(argv, **kw):
        if "replace" in argv and not raced:
            raced.append(1)
            assert real_run(_real_ml_cli() + ["set", "repos.b", "/b"], **kw).returncode == 0
        return real_run(argv, **kw)

    monkeypatch.setattr(machine_local_spawn, "run_bounded", racing)

    mr.registry_set("repos.c", "/c")

    flat = mr.merged_flat_registry()
    assert raced and flat["repos.a"] == "/a" and flat["repos.b"] == "/b" and flat["repos.c"] == "/c"
    assert sorted(p.name for p in reg_dir.iterdir() if (p.name.startswith(".") or p.suffix == ".tmp") and p.name != ".registry-write.os-lock") == []


def test_registry_set_refused_write_raises_oserror_and_leaves_the_file_byte_identical(monkeypatch, tmp_path):
    import subprocess

    from coordinator_core import machine_local_spawn

    reg_dir = tmp_path / "reg"
    reg_dir.mkdir()
    target = reg_dir / "registry.local.toml"
    target.write_text("schema = 1\n\"repos.a\" = '/a'\n", encoding="utf-8")
    before = target.read_bytes()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    monkeypatch.setattr(
        machine_local_spawn, "run_bounded", lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "refused\n"),
    )

    with pytest.raises(OSError, match="refused"):
        mr.registry_set("repos.c", "/c")
    assert target.read_bytes() == before


def test_registry_unset_removes_only_the_named_key_through_the_replace_verb(monkeypatch, tmp_path):
    reg_dir = tmp_path / "reg"
    reg_dir.mkdir()
    target = reg_dir / "registry.local.toml"
    target.write_text("schema = 1\n\"repos.a\" = '/a'\n\"repos.b\" = '/b'\n", encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))

    assert mr.registry_unset("repos.a") is True
    assert mr.registry_unset("repos.a") is False

    flat = mr.merged_flat_registry()
    assert "repos.a" not in flat and flat["repos.b"] == "/b"


# --- registry_get_strict: unset is None, unreadable raises ---------------------

_STRICT_KEY = "disk_budget.caps"


def _strict_registry(monkeypatch, tmp_path, text):
    reg = _empty_registry(monkeypatch, tmp_path)
    (reg / "registry.local.toml").write_text(text, encoding="utf-8")
    return reg


@pytest.mark.parametrize("text", [None, "schema = 1\n", f"\"{_STRICT_KEY}\" = ''\n"])
def test_registry_get_strict_unset_is_none(monkeypatch, tmp_path, text):
    if text is None:
        monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path / "no-such-dir"))
    else:
        _strict_registry(monkeypatch, tmp_path, text)
    assert mr.registry_get_strict(_STRICT_KEY, environ={}) is None


def test_registry_get_strict_set_follows_a_reference(monkeypatch, tmp_path):
    _strict_registry(monkeypatch, tmp_path, f"\"{_STRICT_KEY}\" = '${{other.key}}'\n\"other.key\" = 'uv_cap=1'\n")
    assert mr.registry_get_strict(_STRICT_KEY, environ={}) == "uv_cap=1"
    assert mr.registry_get_strict(_STRICT_KEY, environ={}) == mr.registry_get(_STRICT_KEY, environ={})


def test_registry_get_strict_unparseable_raises_and_is_not_memoized(monkeypatch, tmp_path):
    reg = _strict_registry(monkeypatch, tmp_path, "not = = toml\n")
    assert mr.registry_get(_STRICT_KEY, environ={}) is None
    for _ in range(2):
        with pytest.raises(mr.RegistryUnreadable):
            mr.registry_get_strict(_STRICT_KEY, environ={})
    (reg / "registry.local.toml").write_text(f"\"{_STRICT_KEY}\" = 'uv_cap=2'\n", encoding="utf-8")
    assert mr.registry_get_strict(_STRICT_KEY, environ={}) == "uv_cap=2"


def test_registry_get_strict_override_wins_before_any_file_is_read(monkeypatch, tmp_path):
    _strict_registry(monkeypatch, tmp_path, "not = = toml\n")
    env = {"MACHINE_LOCAL_DISK_BUDGET_CAPS": "uv_cap=3"}
    assert mr.registry_get_strict(_STRICT_KEY, environ=env) == "uv_cap=3"


def test_registry_get_strict_unreadable_file_raises(monkeypatch, tmp_path):
    _strict_registry(monkeypatch, tmp_path, f"\"{_STRICT_KEY}\" = 'uv_cap=4'\n")

    def _denied(path):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(mr, "read_bytes_shared", _denied)
    with pytest.raises(mr.RegistryUnreadable):
        mr.registry_get_strict(_STRICT_KEY, environ={})


def test_registry_get_strict_directory_where_a_file_belongs_raises(monkeypatch, tmp_path):
    reg = _empty_registry(monkeypatch, tmp_path)
    (reg / "registry.local.toml").mkdir()
    with pytest.raises(mr.RegistryUnreadable):
        mr.registry_get_strict(_STRICT_KEY, environ={})


def test_registry_get_strict_table_shaped_key_raises(monkeypatch, tmp_path):
    _strict_registry(monkeypatch, tmp_path, "[disk_budget.caps]\nuv_cap = 5\n")
    with pytest.raises(mr.RegistryUnreadable):
        mr.registry_get_strict(_STRICT_KEY, environ={})


@pytest.mark.parametrize("ref", ["no.such.key", _STRICT_KEY])
def test_registry_get_strict_dangling_or_cyclic_reference_raises(monkeypatch, tmp_path, ref):
    _strict_registry(monkeypatch, tmp_path, f"\"{_STRICT_KEY}\" = '${{{ref}}}'\n")
    with pytest.raises(mr.RegistryUnreadable):
        mr.registry_get_strict(_STRICT_KEY, environ={})
