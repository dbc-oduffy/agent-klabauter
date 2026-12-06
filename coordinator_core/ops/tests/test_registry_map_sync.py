"""
coordinator_core.ops.tests.test_registry_map_sync

Regression coverage for OP_MODULE_MAP (coordinator_core/ops/_registry_map.py),
the op-name -> owning-module lazy-import seam added for F6 / agent-klabauter-windows-
portability section C4 (lazy op registration).

Coverage:
  (a) OP_MODULE_MAP-vs-live-registry parity -- every op key that self-registers
      via coordinator_core.ops's EAGER import path is also present in
      OP_MODULE_MAP (and vice versa). A missing map entry doesn't break
      dispatch_message (the SAFE FALLBACK in ipc._lazy_import_and_lookup
      degrades to a full coordinator_core.ops import), but it silently loses
      the perf win the map exists for, so this is a straight sync check --
      not gated on the fallback's never-worse behavior.
  (b) the C4 never-worse invariant end-to-end, in a subprocess (real process
      isolation is required -- this test file, like ~50 other test files in
      this suite, does a bare `import coordinator_core.ops` at collection
      time via other modules in the same pytest session, so sys.modules /
      coordinator_core.ipc._REGISTRY are already fully populated by the time
      any in-process assertion here would run):
        (b1) dispatching a MAPPED op (lazy is unconditional since 2026-08-22)
             ("ping") imports ONLY that op's owning module
             (coordinator_core.ops.ping) -- not the rest of the ~55-module
             eager-import list (spot-checked via coordinator_core.ops.
             handoff_children, an unrelated module never touched by the ping
             dispatch path).
        (b2) with OP_MODULE_MAP missing the
             entry for a real, registerable op ("workflow.scaffold", entry
             deleted in-process to simulate map drift/staleness), dispatching
             that op still succeeds -- proving the SAFE FALLBACK
             (_eager_import_all()) covers a map gap and dispatch is never
             worse than pre-C4 eager-import correctness.

Spec backlink: pln-agent-klabauter-windows-portability-a48fac section C4
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import coordinator_core.ops  # noqa: F401 -- triggers every op module's register_op(...) side-effect
import coordinator_core.ipc as ipc
from coordinator_core.ops._registry_map import OP_MODULE_MAP, resolves
from coordinator_core.win_portability import no_console_creationflags

import pytest

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


# ---------------------------------------------------------------------------
# (a) static parity -- OP_MODULE_MAP.keys() == live-registry.keys()
# ---------------------------------------------------------------------------


def test_op_module_map_matches_live_registry():
    # Lazy is unconditional since 2026-08-22, so the live registry is EMPTY until
    # something forces registration -- without this call every OP_MODULE_MAP entry
    # reads as "stale", which is what this assert reported before the fix. This is
    # the sanctioned full-registration caller pattern (see ops/__init__.py's
    # _eager_import_all docstring), the same one C4's census enumerators and C17's
    # warm-server preload use.
    import coordinator_core.hooks as _hooks_pkg
    import coordinator_core.ops as _ops_pkg

    # BOTH packages, not just ops. OP_MODULE_MAP carries hooks.* keys, but
    # coordinator_core.hooks is a parallel registration surface with its OWN
    # _eager_import_all (see hooks/__init__.py) -- forcing only the ops side leaves
    # every hooks.* key reading as "stale in map", which is exactly what this assert
    # reported. Two packages, one registry.
    _ops_pkg._eager_import_all()
    _hooks_pkg._eager_import_all()

    live_keys = set(ipc._REGISTRY.keys())
    map_keys = set(OP_MODULE_MAP.keys())

    missing_from_map = live_keys - map_keys
    stale_in_map = map_keys - live_keys

    assert not missing_from_map, (
        f"{sorted(missing_from_map)!r} are registered in coordinator_core.ipc._REGISTRY "
        f"(via eager import of coordinator_core.ops) but absent from "
        f"coordinator_core.ops._registry_map.OP_MODULE_MAP. dispatch_message's lazy-miss "
        f"path still works via the SAFE FALLBACK (full coordinator_core.ops import), but "
        f"these ops silently lose the C4 targeted-import perf win -- add them to OP_MODULE_MAP."
    )
    assert not stale_in_map, (
        f"{sorted(stale_in_map)!r} are present in OP_MODULE_MAP but not in the live "
        f"coordinator_core.ipc._REGISTRY -- stale/renamed entries. A stale entry degrades "
        f"gracefully via the SAFE FALLBACK (see ipc._lazy_import_and_lookup docstring), "
        f"but should be cleaned up: either the op was removed/renamed, or its owning "
        f"module no longer registers it under this key."
    )


_MAPPED_OP_SUBPROCESS_SCRIPT = textwrap.dedent(
    """
    import asyncio
    import sys

    import coordinator_core.ops  # noqa: F401 -- lazy is unconditional: registers nothing
    import coordinator_core.ipc as ipc

    # Sanctioned unstamped-dispatch caller (ipc.py :: allow_unstamped_dispatch):
    # this tree is a development clone with no engine build stamp, and the test is
    # deliberate manual dispatch. Same carve-out benchmarks/catering_path_bench.py
    # uses. Without it every dispatch below refuses with -32005 before reaching the
    # targeted-import behaviour this test exists to prove.
    ipc.allow_unstamped_dispatch()

    assert "coordinator_core.ops.ping" not in sys.modules, (
        "coordinator_core.ops.ping must not be imported yet under lazy mode "
        "before dispatch -- otherwise this test cannot prove targeted import."
    )
    assert not ipc._REGISTRY, (
        f"_REGISTRY must start empty under lazy mode; got {sorted(ipc._REGISTRY.keys())!r}"
    )

    msg = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}
    resp = asyncio.new_event_loop().run_until_complete(ipc.dispatch_message(msg))
    assert "result" in resp, f"ping dispatch must succeed; got {resp!r}"
    assert resp["result"]["ok"] is True

    assert "coordinator_core.ops.ping" in sys.modules, (
        "dispatching the mapped op 'ping' must import its owning module "
        "coordinator_core.ops.ping."
    )
    assert "coordinator_core.ops.handoff_children" not in sys.modules, (
        "dispatching the mapped op 'ping' must NOT import an unrelated op module "
        "(coordinator_core.ops.handoff_children) -- a mapped-op dispatch should do a "
        "targeted single-module import, not the whole-package eager-import fallback."
    )
    print("MAPPED_OP_TARGETED_IMPORT_OK")
    """
)

_UNMAPPED_OP_SUBPROCESS_SCRIPT = textwrap.dedent(
    """
    import asyncio
    import sys

    import coordinator_core.ops  # noqa: F401 -- lazy is unconditional: registers nothing
    import coordinator_core.ipc as ipc

    # Sanctioned unstamped-dispatch caller (ipc.py :: allow_unstamped_dispatch):
    # this tree is a development clone with no engine build stamp, and the test is
    # deliberate manual dispatch. Same carve-out benchmarks/catering_path_bench.py
    # uses. Without it every dispatch below refuses with -32005 before reaching the
    # targeted-import behaviour this test exists to prove.
    ipc.allow_unstamped_dispatch()
    from coordinator_core.ops import _registry_map

    assert "workflow.scaffold" in _registry_map.OP_MODULE_MAP, (
        "test fixture assumption broken: 'workflow.scaffold' must be a real "
        "OP_MODULE_MAP entry for this deliberate-removal test to be meaningful."
    )
    del _registry_map.OP_MODULE_MAP["workflow.scaffold"]

    assert not ipc._REGISTRY, (
        f"_REGISTRY must start empty under lazy mode; got {sorted(ipc._REGISTRY.keys())!r}"
    )

    msg = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "workflow.scaffold",
        "params": {"name": "demo-workflow", "description": "a demo workflow"},
    }
    resp = asyncio.new_event_loop().run_until_complete(ipc.dispatch_message(msg))
    assert resp.get("error", {}).get("code") == -32601, (
        f"an unmapped op must answer not-found, never import the whole op tree; got {resp!r}"
    )
    assert "coordinator_core.ops.handoff_children" not in sys.modules, (
        "an unmapped op miss must not import the whole op tree on the request thread"
    )
    print("UNMAPPED_OP_FALLBACK_OK")
    """
)


def _run_subprocess_script(script: str) -> subprocess.CompletedProcess:
    # PYTHONPATH must point at the agent-klabauter repo root so the subprocess can
    # import coordinator_core regardless of the parent process's cwd (this
    # test file may be collected as part of a larger pytest run rooted
    # elsewhere) -- mirrors coordinator_core/tests/test_invoke_main.py's
    # _make_env() PYTHONPATH-injection pattern.
    import os
    project_root = str(Path(__file__).resolve().parents[3])
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{project_root}{os.pathsep}{existing_pp}" if existing_pp else project_root
    return subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=project_root,
        env=env,
        **no_console_creationflags(),
    )


# ---------------------------------------------------------------------------
# resolves() predicate -- the C3 resolver used by the codemodded assertions
# across the wider test suite (docs/plans/2026-08-22-the-import-path-costs-
# nothing.md § C3). This module's own `assert not ipc._REGISTRY` lines above
# stay real registry reads (empty-registry is the very fact being proved,
# which resolves() would trivially satisfy via OP_MODULE_MAP) -- these tests
# cover the predicate itself, not a codemod of this file's own assertions.
# ---------------------------------------------------------------------------


def test_resolves_true_for_op_module_map_key():
    assert resolves("ping")


def test_resolves_true_for_live_registry_key_absent_from_map():
    # Any key present in the live _REGISTRY (this test file already imports
    # coordinator_core.ops, populating it eagerly) must resolve, independent
    # of OP_MODULE_MAP membership.
    live_only_keys = set(ipc._REGISTRY.keys()) - set(OP_MODULE_MAP.keys())
    if not live_only_keys:
        pytest.skip("no live-registry key currently absent from OP_MODULE_MAP")
    assert resolves(next(iter(live_only_keys)))


def test_resolves_false_for_unknown_key():
    assert not resolves("definitely.not.a.real.op")


def test_mapped_op_dispatch_imports_only_its_module():
    result = _run_subprocess_script(_MAPPED_OP_SUBPROCESS_SCRIPT)
    assert result.returncode == 0, (
        f"subprocess failed (stdout={result.stdout!r}, stderr={result.stderr!r})"
    )
    assert "MAPPED_OP_TARGETED_IMPORT_OK" in result.stdout


def test_unmapped_op_dispatch_answers_not_found_without_whole_package_import():
    result = _run_subprocess_script(_UNMAPPED_OP_SUBPROCESS_SCRIPT)
    assert result.returncode == 0, (
        f"subprocess failed (stdout={result.stdout!r}, stderr={result.stderr!r})"
    )
    assert "UNMAPPED_OP_FALLBACK_OK" in result.stdout


# ---------------------------------------------------------------------------
# (c) tracked-at-HEAD ratchet -- every map target ships in a clean checkout
# ---------------------------------------------------------------------------


def _untracked_targets(targets, tracked_paths):
    """Return the sorted target modules with no .py file or package __init__.py in tracked_paths."""
    missing = []
    for module in sorted(set(targets)):
        rel = module.replace(".", "/")
        if f"{rel}.py" not in tracked_paths and f"{rel}/__init__.py" not in tracked_paths:
            missing.append(module)
    return missing


def test_untracked_target_detector_flags_missing_and_accepts_tracked():
    tracked = {"pkg/a.py", "pkg/b/__init__.py"}
    assert _untracked_targets(["pkg.a", "pkg.b"], tracked) == []
    assert _untracked_targets(["pkg.a", "pkg.c"], tracked) == ["pkg.c"]


def test_every_registry_map_target_module_is_tracked_at_head():
    repo_root = Path(__file__).resolve().parents[3]
    result = subprocess.run(
        ["git", "-C", str(repo_root), "ls-tree", "-r", "--name-only", "HEAD", "--", "coordinator_core"],
        capture_output=True,
        text=True,
        **no_console_creationflags(),
    )
    assert result.returncode == 0, f"git ls-tree failed: {result.stderr!r}"
    tracked = set(result.stdout.splitlines())
    missing = _untracked_targets(OP_MODULE_MAP.values(), tracked)
    assert not missing, (
        f"OP_MODULE_MAP targets not tracked at HEAD (a clean checkout lacks them): {missing}"
    )
