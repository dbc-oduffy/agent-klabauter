"""
conftest.py — tree-wide machine-local registry isolation, plus shared fixtures
and helpers for cruft-sweep tests.

Spec backlink: docs/plans/2026-06-09-distill-cruft-sweep.md § C1/C2

Review: code-reviewer (F9) — run(), bp(), and _make_stale_uuid_dir() were
copy-pasted across 4+ test files; extracted here so updates land in one place.
Individual test files retain their own definitions for backward compatibility
(import from conftest is opt-in); this file provides them as pytest-importable
helpers and as fixtures where appropriate.

Isolation: helpers never touch real ~/.claude/ state; they operate exclusively
on tmp_path fixtures passed by callers. The two autouse fixtures below extend
that guarantee from a per-helper discipline to a tree-wide one for the ONE
piece of machine state this tree can reach and no other hygiene notices — the
live machine-local registry. See
``coordinator_core.testing.registry_sandbox`` for the 2026-07-28 incident that
motivated them and for why ``MACHINE_LOCAL_REGISTRY_DIR`` (rather than
``COORDINATOR_SETTINGS_HOME``) is the correct lever.
"""

import os
import shutil
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.testing.registry_sandbox import (
    fail_on_live_registry_write_fixture,
    fail_on_run_output_root_leak_fixture,
)

# Arrival tests load `coordinator/bin/*.py` CLIs by path; those CLIs' `import lib` bootstrap
# needs `coordinator/bin` itself importable, as `coordinator/bin/tests/conftest.py` arranges.
_BIN_DIR = Path(__file__).resolve().parents[1] / "bin"
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))


# Autouse across this whole tree, and deliberately DETECTION rather than
# redirection. The obvious prevention — arming ``MACHINE_LOCAL_REGISTRY_DIR``
# for every test — was tried and rejected: that variable is rung 1 of the
# registry ladder, above the ``CLAUDE_HOME``/``COORDINATOR_SETTINGS_HOME``
# rung that this tree's existing isolation idiom uses, so an ambient value
# silently OVERRIDES the isolation such tests already set up for their
# subprocesses (``env = dict(os.environ); env["CLAUDE_HOME"] = tmp``). Six
# tests across four files broke on it. A guard that changes what passing tests
# resolve is not a guard. Shared implementation: see
# ``coordinator_core.testing.registry_sandbox.fail_on_live_registry_write_fixture``
# (Review: code-reviewer, Finding 3, 2026-07-28 — was a byte-identical copy
# duplicated with ``coordinator/bin/conftest.py``; factored into one place).
_fail_on_live_registry_write = pytest.fixture(autouse=True)(fail_on_live_registry_write_fixture)

# Same detection for the real `run-output-roots/` dir (a dispatch emit's declaration, written
# by in-process or subprocess code): fails only on a throwaway-rooted declaration.
_fail_on_run_output_root_leak = pytest.fixture(autouse=True)(fail_on_run_output_root_leak_fixture)


# 2026-09-22 addition: several tests in this tree invoke a CLI's own main()
# in-process (importlib-loaded, sys.argv patched) rather than as a real
# subprocess, but that main() still reaches `cc_invoke.route()` for its
# schema ops, and State-2 there spawns an actual `coordinator_core.invoke`
# child carrying `{**os.environ}` (`_build_subprocess_env`) -- the identical
# ambient-inheritance shape `coordinator/bin/conftest.py`'s
# `_pin_warm_disabled_for_subprocess_clis` exists to close for its own tree,
# just reached one call deeper (through an in-process main(), not a spawned
# CLI subprocess) rather than through a direct child. On a box that opted
# into warmth via the machine-local registry rung (unset `COORDINATOR_WARM`
# env, `warm/settings.py`'s rung 2), that inheritance silently routes this
# tree's CLI-driving tests onto the box-shared warm server: a miss there has
# no cold fallback (DR-215) and blocks on a bounded warm-boot wait before
# failing loud, well past this suite's expected per-test budget.
# `COORDINATOR_WARM=0` always wins over the registry rung (`warm/settings.py`
# precedence), so pinning it here forces every such call onto the cold route
# regardless of the box, matching `coordinator/bin/conftest.py`'s existing
# pin for its own tree.
@pytest.fixture(autouse=True)
def _pin_warm_disabled_for_cli_driving_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_WARM", "0")


# TRAP: a global commit.gpgsign=true makes every temp-repo seed `git commit`
# exit 128. Signing is turned off in each NEW repo's own .git/config via a
# git template dir; never export GIT_CONFIG_COUNT/KEY/VALUE here -- that
# process-wide env reaches every real repo's git child and gates the
# in-process snapshot path.
@pytest.fixture(autouse=True)
def _temp_repos_sign_off_locally(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    template = tmp_path_factory.mktemp("git-template")
    (template / "config").write_text(
        "[commit]\n\tgpgsign = false\n[tag]\n\tgpgsign = false\n"
        "[help]\n\tformat = web\n[web]\n\tbrowser = noop\n"
        "[browser \"noop\"]\n\tcmd = echo not-opening-browser-for:\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_TEMPLATE_DIR", str(template))


# NEGATIVE SPEC: this conftest holds no process-spawning helper, and must not
# regain one. A conftest cannot carry `@pytest.mark.cadence` — a marker only
# tiers the test that declares it — so a spawn site here is untierable by
# construction and lands on whatever tier its importers run at. The
# `SCRIPT`/`run()`/`bp()` cruft-sweep helpers that used to live here were
# removed once their callers were excised (2026-08-07 cull); a spawning helper
# belongs in a uniquely-named sibling module, per the import-shadowing note
# above.


@pytest.fixture(autouse=True)
def _reclaim_publish_shadow_trees(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory):
    """Points the cross-process shadow store at a per-test dir (one override in `shadow_store`,
    honoured by a publish module loaded at any time), then reclaims the process-local shadows.
    A store entry is retained, never rmtree'd, by cleanup; the per-test root keeps a test's
    adopted tree out of the real Temp store."""
    from coordinator_core.percolate import shadow_store

    store = tmp_path_factory.mktemp("publish-shadow-store")
    mp = pytest.MonkeyPatch()
    mp.setattr(shadow_store, "ROOT_OVERRIDE", store)
    try:
        yield
        for module in list(sys.modules.values()):
            cache = getattr(module, "_MATERIALIZED_REF_CACHE", None)
            cleanup = getattr(module, "_cleanup_shadow_roots", None)
            if cache is None or cleanup is None:
                continue
            if cache:
                cleanup(tuple(cache.values()))
                cache.clear()
            getattr(module, "_STORE_SHADOWS", {}).clear()
    finally:
        mp.undo()
        shutil.rmtree(store, ignore_errors=True)


def _make_stale_uuid_dir(parent: Path, uuid: str, age_days: int = 15) -> Path:
    d = parent / uuid
    d.mkdir(parents=True, exist_ok=True)
    (d / "dummy.txt").write_text("session data")
    old_mtime = time.time() - age_days * 86400
    os.utime(d, (old_mtime, old_mtime))
    return d
