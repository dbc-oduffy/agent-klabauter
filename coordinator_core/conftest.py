"""Suite-root conftest — suite-wide quarantine of the real user home directory.

Lives at ``coordinator_core/`` rather than the repo root so that it still
loads under a ``rootdir = coordinator_core`` invocation — when the path
argument's ancestry reaches ``coordinator_core/pytest.ini`` first, that file
wins as the configfile, ``confcutdir`` becomes ``coordinator_core/``, and the
repo-root conftest sits above the cut and never loads. That is specific to
that invocation: for a whole-suite run rootdir is the repo root
(``pyproject.toml``'s ``[tool.pytest.ini_options]`` is the configfile) and a
repo-root ``conftest.py`` does load — see the one at the repo root, which
relies on exactly that to fix the lazy-ops import-ordering hazard.

Why this exists
---------------
Dozens of tests in this suite sandbox the home directory with
``monkeypatch.setenv("HOME", str(tmp_path))``. On POSIX that is sufficient:
``os.path.expanduser("~")`` consults ``HOME`` first. **On Windows it is a
no-op** — ``expanduser`` prefers ``USERPROFILE`` (and then
``HOMEDRIVE``+``HOMEPATH``), falling back to ``HOME`` only when all of those
are absent. ``USERPROFILE`` is always set on Windows, so the sandbox is
bypassed and the code under test resolves the REAL ``C:\\Users\\<you>``.

That is not a theoretical leak. On 2026-07-20 three sibling repos independently
reported that running this suite on Windows wrote a pytest tmpdir into the real
``~/.claude`` content-root pointer, repointing every coordinator skill on the machine at a
directory that vanishes on the next tmp reap. The three cross-repo inbox memos of
2026-07-20 (pointer-test-clobbers-real-home, pointer-test-corrupts-live-machine-config,
windows-test-home-leak) record it.

The fix is structural rather than per-site: point EVERY home-resolution
variable at a throwaway per-test directory before the test runs. A test that
then sets only ``HOME`` still isolates correctly on POSIX, and on Windows
resolves into the quarantine instead of the real profile — so the failure mode
degrades from "silently corrupts live machine config" to "assertion fails in a
tmpdir". Per-site ``HOME``/``USERPROFILE`` pairing remains the clearer thing to
write (see ``coordinator_core.testing.home_sandbox.sandbox_home``); this
fixture is the backstop for the ones nobody remembered to pair.
"""

from __future__ import annotations

import importlib
import os

# Pytest runs in process. Tests that exercise a served route set it explicitly.
os.environ.pop("COORDINATOR_EXECUTION_ROUTE", None)

import re
import shutil
import site
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

import sys

import pytest

# Every child a test spawns is windowless on Windows. A pytest under a console-less parent
# (an agent's shell) otherwise opens one console window per git/python child, flashing and
# stealing the PM's focus about once a second. Tests call subprocess directly in hundreds of
# sites, so the default lives here (loaded under both rootdirs: the repo root's conftest imports
# this module), not in a helper. An explicit creationflags value wins.
if sys.platform == "win32" and not getattr(__import__("subprocess").Popen.__init__, "_windowless", False):
    import subprocess as _subprocess

    _popen_init = _subprocess.Popen.__init__

    def _windowless_popen_init(self, *args, **kwargs) -> None:
        # creationflags is Popen's 14th positional parameter; a caller passing it positionally keeps it.
        if len(args) < 14 and not kwargs.get("creationflags"):
            kwargs["creationflags"] = _subprocess.CREATE_NO_WINDOW
        _popen_init(self, *args, **kwargs)

    _windowless_popen_init._windowless = True
    _subprocess.Popen.__init__ = _windowless_popen_init

# BV-20260927-03: under a `rootdir = coordinator_core` invocation (this
# file's own ``pytest.ini`` wins as configfile, confcutdir excludes the
# repo-root conftest — see this module's docstring), nothing upstream of
# THIS import has put the checkout root on sys.path yet. An unrelated,
# box-wide editable install of the PUBLISHED engine elsewhere on sys.path
# (e.g. a `.pth` pointing at `/root/klabauter`) can therefore win the
# `coordinator_core` package resolution below, and pytest's own conftest
# loader then raises ImportPathMismatchError. Force this checkout to win,
# regardless of what COORDINATOR_ENGINE_ROOT says for other (non-test)
# callers — that resolution is a separate, load-bearing concern untouched
# here.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT in sys.path:
    sys.path.remove(_REPO_ROOT)
sys.path.insert(0, _REPO_ROOT)
for _mod_name in [
    n for n in sys.modules if n == "coordinator_core" or n.startswith("coordinator_core.")
]:
    _mod_file = getattr(sys.modules[_mod_name], "__file__", None) or ""
    if _mod_file and not os.path.abspath(_mod_file).startswith(_REPO_ROOT):
        del sys.modules[_mod_name]


# Capture the tripwire's live paths before removing overrides for collection and child processes.
from coordinator_core.testing import setup_test_guard as _setup_test_guard  # noqa: E402

_HOST_HOME_KEYS = ("CLAUDE_CONFIG_DIR", "CLAUDE_HOME", "CODEX_HOME", "GROK_HOME")
_INHERITED_HOST_HOMES = {name: os.environ.pop(name) for name in _HOST_HOME_KEYS if name in os.environ}


def _refuse_over_depth() -> None:
    """Exit 4 when this session nests past ``spawn_depth.MAX_DEPTH``.

    Runs at import, ahead of every heavy import below, and again in ``pytest_configure``:
    ``enter_session`` is idempotent per process, so the second call only re-checks. The
    root ``conftest.py`` loads this module too, so both rootdir regimes share one check.
    """
    from coordinator_core.testing import spawn_depth

    depth = spawn_depth.enter_session(os.environ)
    if depth > spawn_depth.MAX_DEPTH:
        pytest.exit(
            f"refused: pytest nesting depth {depth} exceeds {spawn_depth.MAX_DEPTH} "
            f"({spawn_depth.ENV_KEY}); a pytest launched from a pytest-launched pytest is not allowed",
            returncode=4,
        )


_refuse_over_depth()

# The node route sits outside the windowless wrap, and here so the checkout's own package is bound.
pytest.register_assert_rewrite("coordinator_core.testing.process_starts")
from coordinator_core.testing import node_starts, process_starts  # noqa: E402

node_starts.install()

# trap: a test faking sys.platform=win32 creates AppData/ under the real HOME unless the host's
# engine's default slot dir is pinned first; pinning any other dir would split the spawn cap.
from coordinator_core.machine_local_spawn import _slot_dir  # noqa: E402

os.environ.setdefault("MACHINE_LOCAL_SLOT_DIR", str(_slot_dir()))

_ENGINE_ROOT_ASSERTED_MODULES = ("coordinator_core", "coordinator_core.sizing_assemble")


def _assert_engine_under_repo_root(repo_root: str, module_names=_ENGINE_ROOT_ASSERTED_MODULES) -> None:
    """Raise when any named module resolves outside ``repo_root``.

    A mirror or published checkout winning the import would run the suite
    against foreign engine code; the message names both paths.
    """
    import importlib

    root = os.path.normcase(os.path.realpath(repo_root))
    for name in module_names:
        origin = getattr(importlib.import_module(name), "__file__", None) or ""
        resolved = os.path.normcase(os.path.realpath(origin)) if origin else ""
        try:
            inside = bool(resolved) and os.path.commonpath([root, resolved]) == root
        except ValueError:
            inside = False
        if not inside:
            raise RuntimeError(
                f"engine-root assertion: {name} resolved to {origin or '<no __file__>'}, "
                f"outside repo root {repo_root}; the suite would test a foreign engine copy"
            )


_assert_engine_under_repo_root(_REPO_ROOT)

from coordinator_core import memo_corpus
from coordinator_core.benchmarks.isolated_clone import CloneTeardownLeak, rmtree_or_raise
# Marked before the import so the plugin registration in the repo-root conftest finds it already
# loaded through the rewrite hook, not as an "already imported" PytestAssertRewriteWarning.
pytest.register_assert_rewrite("coordinator_core.testing.fs_containment")
from coordinator_core.testing import fs_containment
from coordinator_core.testing.fs_containment import _install_counted_numbered_dir

# Here as well as in the fs_containment plugin: under `coordinator_core/pytest.ini` the
# repo-root conftest that registers that plugin sits above confcutdir and never loads.
_install_counted_numbered_dir()

# Box-scoped, not directory-scoped: admission thresholds come from machine-local, so a
# configured, loaded box would make every CLI-driving test hold up to `max_hold_s`
# (docs/plans/2026-09-27-load-aware-workflow-admission.md, C4). Set at IMPORT time so a
# `coordinator_core/pytest.ini`-rooted invocation (where the repo-root conftest never
# loads) is covered too, and so a spawned subprocess inherits it.
os.environ.setdefault("COORDINATOR_WORKFLOW_ADMISSION_DISABLE", "1")


def _drop_inherited_execution_route() -> None:
    """A pytest process is never a warm server. A run spawned by one inherits
    its route, under which `queue.append` ignores `QUEUE_APPEND_OUTPUT_ROOT`
    and test writes land in the live `state/` queues."""
    os.environ.pop("COORDINATOR_EXECUTION_ROUTE", None)


_drop_inherited_execution_route()

_REAL_UNLINK = os.unlink
_REAL_RMDIR = os.rmdir
_REAL_WALK = os.walk
_REAL_JOIN = os.path.join
_REAL_OPEN = os.open

# ---------------------------------------------------------------------------
# Package-conftest visibility patch (2026-07-28 — bare-file-arg Package-cache
# clobber)
# ---------------------------------------------------------------------------
#
# WHY THIS EXISTS. A multi-file `pytest` invocation that mixes a bare file
# path (no `::test_name` suffix) sitting directly under a Package directory
# with OTHER args that revisit one of that Package's own subpackages can make
# a whole subpackage's conftest fixtures (e.g. `handoff_repo` in
# coordinator_core/ops/tests/conftest.py) invisible to some — not all — of the
# tests in that subpackage, with pytest reporting "fixture 'X' not found" even
# though the conftest imported cleanly and the fixture is defined. Minimal
# repro (confirmed on pytest 9.1.1, no repo-side conftest or testpaths change
# involved — reproduces identically under `--confcutdir=coordinator_core`,
# which excludes the repo-root conftest entirely):
#
#     python3 -m pytest \
#         coordinator_core/ops/tests/test_handoff_reconcile_report.py \
#         coordinator_core/test_baton_assemble.py \
#         coordinator_core/ops/tests/test_handoff_archive_transition.py -q
#
# MECHANISM (verified via a diagnostic pytest plugin patching
# `_pytest.main.Session.collect`/`pytest_collectstart`, not guessed):
# `Session.collect()` walks each cmdline arg's path components against a
# `self._collection_cache` keyed by the PARENT collector object, so revisiting
# an already-collected Package normally reuses its cached children — EXCEPT
# for one case: `handle_dupes = not (len(matchparts) == 1 and
# matchparts[0].is_file())`, a narrow carve-out (pytest's own comment: "files
# given directly multiple times on the command line should not be
# deduplicated") that fires whenever the CURRENT hop's remaining match is a
# single bare file. `coordinator_core/test_baton_assemble.py` above is such a
# bare file, and it sits directly under Package(coordinator_core) — so
# collecting IT invalidates the cache entry for Package(coordinator_core)
# itself (the cache dict is unconditionally overwritten even when
# handle_dupes=False), silently minting a FRESH duplicate
# Package(coordinator_core/ops) -> Package(coordinator_core/ops/tests) chain.
# A later arg that redescends into that subpackage (here,
# test_handoff_archive_transition.py) attaches to the NEW duplicate Package
# instance, but `coordinator_core/ops/tests/conftest.py` was already parsed
# under the ORIGINAL (now-orphaned) Package instance, so its FixtureDefs carry
# `.node` pointing at the orphan. `_pytest.fixtures.FixtureManager
# ._matchfactories` (fixtures.py) matches primarily by NODE IDENTITY
# (`fixturedef.node in parent_nodes`) and — this is the actual gap — only
# falls back to matching by the `baseid` STRING (e.g. `'ops/tests'`) when
# `fixturedef.node is None`. When `.node` is set but simply belongs to an
# orphaned duplicate, neither branch matches and the fixture is dropped from
# that item's closure with no error at collection time, surfacing later as a
# "fixture not found" at test setup.
#
# THE FIX. Restore `baseid` string matching as an unconditional FALLBACK —
# never a replacement — for node-identity matching, exactly per pytest's own
# comment on the string branch ("legacy/plugins"). `baseid` is derived from
# the same node's nodeid at FixtureDef-construction time and does not go
# stale when a duplicate Package is minted, so it is strictly safe as a
# second check: every fixturedef `_matchfactories` used to yield still gets
# yielded (node-identity match still tried first); this only ADDS fixturedefs
# whose `.node` is a stale/orphaned duplicate of a node still on the current
# item's `baseid`-prefix chain.
#
# NEGATIVE SPEC
#   - Does NOT touch fixture SELECTION when multiple same-name fixturedefs
#     legitimately override each other (module overrides conftest, etc.) —
#     the override-resolution index math in `_get_active_fixturedef` is
#     untouched; this only affects which candidates make it into the
#     `fixturedefs` list `_matchfactories` filters, adding candidates that
#     `baseid` alone already says belong on this item's ancestor chain.
#   - Does NOT change pytest's collection/caching behavior itself — the
#     duplicate-Package minting still happens; this patches only the
#     downstream fixture-visibility symptom, because the alternative (forcing
#     pytest to never mint a duplicate Package) means monkeypatching
#     `Session.collect()`'s cache-invalidation logic, a far larger surface
#     with far more ways to silently change unrelated collection behavior.
#   - Applied defensively at BOTH levels, method and attribute.
#     `_matchfactories` is patched by NAME (`hasattr`), not assumed present.
#     `FixtureDef.node` is likewise read via `getattr(..., None)`, NOT
#     attribute access — it does not exist on every supported pytest. On
#     pytest 9.0.3 upstream `_matchfactories` matches on `baseid` ALONE and
#     `FixtureDef` carries no `.node` at all; the duplicate-Package gap this
#     block works around simply does not exist there. A bare `fixturedef.node`
#     therefore raised `AttributeError: 'FixtureDef' object has no attribute
#     'node'` inside the fixture closure of EVERY collected item — 4800
#     collection errors, the entire suite unrunnable, on a machine whose only
#     sin was a slightly older pytest (observed on a clean Windows install,
#     2026-07-28). With the `getattr`, 9.0.3 falls through to the `baseid`
#     branch and reproduces upstream 9.0.3 behavior exactly, while 9.1.x still
#     gets node-identity-first matching — one expression, correct on both, no
#     version sniffing.
#     Do NOT "simplify" this into a version check around the patch site: on
#     9.1.x `.node` is an INSTANCE attribute, so a class-level
#     `hasattr(FixtureDef, "node")` reads False there too and would silently
#     disable the fix on the very versions that need it.
#     Worst case in all cases reverts to the status quo (the bug this note
#     describes), never a new failure mode. This block itself pins no pytest
#     version; the repo declares a `>=9.1` floor in pyproject.toml's
#     [project.optional-dependencies].test as a verified-against statement —
#     below 9.1 the duplicate-Package gap does not exist, so this patch is a
#     no-op there and its regression pin proves nothing.
#
# Spec backlink: none (found and fixed in the same session; no antecedent
# plan). Regression pin: coordinator_core/tests/test_package_conftest_bare_
# file_arg_visibility.py, which reproduces the exact 3-arg repro above.
try:
    import _pytest.fixtures as _fx

    def _parent_index(node):
        # A node's ancestor chain is fixed once built, and this runs ~1.4M
        # times per full collection (once per fixture lookup), so the sets are
        # cached on the node itself. Keyed by object, never nodeid: duplicate
        # Packages share a nodeid, which is the very gap this patch handles.
        cached = node.__dict__.get("_mk_parent_index")
        if cached is None:
            parent_nodes = set(node.iter_parents())
            cached = (parent_nodes, {n.nodeid for n in parent_nodes})
            node.__dict__["_mk_parent_index"] = cached
        return cached

    def _matchfactories_with_baseid_fallback(self, fixturedefs, node):
        parent_nodes, parentnodeids = _parent_index(node)
        for fixturedef in fixturedefs:
            fixturedef_node = getattr(fixturedef, "node", None)
            if fixturedef_node is not None and fixturedef_node in parent_nodes:
                yield fixturedef
            elif fixturedef.baseid in parentnodeids:
                yield fixturedef

    if hasattr(_fx.FixtureManager, "_matchfactories"):
        _fx.FixtureManager._matchfactories = _matchfactories_with_baseid_fallback
except ImportError:  # pragma: no cover - defensive, see NEGATIVE SPEC above
    pass

# invariant: captured under the real HOME, before the per-test quarantine; see the PYTHONUSERBASE pin below.
_REAL_USER_BASE = site.getuserbase()


def _capture_real_settings_home() -> str:
    """This operator's REAL settings home (`<home>/.agent-coordinator-settings`,
    else the legacy `.coordinator-claude-settings` while only that exists; the
    leak check refuses both names), resolved
    from the actual account home -- `pwd.getpwuid(os.getuid()).pw_dir` on
    POSIX, `USERPROFILE` captured here (at conftest IMPORT time, before any
    test's `monkeypatch.setenv` can touch it) on Windows. Deliberately NOT
    `_settings_home.settings_home()` itself: that reads `HOME`/`USERPROFILE`,
    which per-test quarantine below has already redirected by the time most
    callers run, and a `COORDINATOR_SETTINGS_HOME` override in the AMBIENT
    environment would make this the wrong comparison target anyway -- the
    leak this guards is a test resolving the operator's real ACCOUNT home,
    not whatever a machine-level override happens to point at.

    Feeds `_settings_home.FORBID_REAL_SETTINGS_HOME_ENV` below (2026-09-18
    incident: an install test wrote 371 launchers into this exact directory
    for real). Returns "" if unresolvable (e.g. no passwd entry in a minimal
    container) -- the guard is then inert rather than fail loud on a box
    where it cannot even name the path it would refuse.
    """
    if os.name == "nt":
        home = os.environ.get("USERPROFILE", "")
    else:
        try:
            import pwd

            home = pwd.getpwuid(os.getuid()).pw_dir
        except (KeyError, ImportError, OSError):
            home = ""
    if not home:
        return ""
    from coordinator_core._settings_home import default_settings_home

    return str(default_settings_home(Path(home)))


_REAL_SETTINGS_HOME = _capture_real_settings_home()


def _flatten_registry_for_seed(table: dict, prefix: str = "") -> dict:
    """Flatten a parsed registry TOML into dotted keys (`repos.agent_klabauter`
    from either a nested `[repos]` table or a quoted top-level dotted key),
    mirroring the read shape `coordinator/lib/resolve-agent-klabauter::_registry_value`
    uses. Used only to seed the quarantine's machine-local registry."""
    flat: dict = {}
    for key, value in table.items():
        dotted = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            flat.update(_flatten_registry_for_seed(value, dotted))
        else:
            flat[dotted] = value
    return flat


def _capture_real_content_root() -> str:
    """Resolve the sibling content checkout ONCE, at collection time, under
    the real (un-quarantined) HOME — used ONLY to locate the manifest to copy
    into a throwaway stub (see ``_build_stub_content_root`` below). The real path itself
    is never seeded into a quarantined test's content-root pointer.

    Same capture-before-quarantine shape as ``_REAL_USER_BASE`` above, for the
    same class of reason. ``coordinator/bin/lib/coordinator_registry.py``
    resolves its manifest (``coordinator/schemas/coordinator-registry.manifest
    .json``, which DR-047 keeps in coordinator-content-repo while this repo owns the engine)
    at IMPORT time, through a ladder whose every live rung is home-anchored:
    the content-root pointer files, the marketplace-cache probe, the flat
    plugin-layout probe, and the machine-local registry CLI all hang off
    ``$HOME``/settings-home. Quarantining HOME therefore does not isolate that
    module — it makes it unresolvable, and it fails loud with an
    install-integrity ``FileNotFoundError`` at import. Every test that loads a
    ``coordinator/bin/`` CLI (in-process via ``SourceFileLoader``, as
    ``baton_assemble.apply._load_doc_new_module`` does, or as a spawned
    subprocess inheriting this environment) dies before reaching its assertion.

    Returns "" when nothing resolves — on a machine with no coordinator-content-repo checkout
    the seeding below is skipped and behavior is unchanged.
    """
    try:
        from coordinator_core.testing.content_root import resolve_content_root

        root = resolve_content_root()
    except Exception:  # pragma: no cover - defensive; a broken resolver must not break collection
        return ""
    return root if root and os.path.isdir(root) else ""


_REAL_CONTENT_ROOT = _capture_real_content_root()

_REAL_DOE_MANIFEST_RELPATH = os.path.join(
    "coordinator", "schemas", "coordinator-registry.manifest.json"
)

_REAL_DOE_CROSS_REPO_MEMO_SCHEMA_RELPATH = os.path.join(
    "coordinator", "schemas", "cross-repo-memo.schema.json"
)

_STUB_DOE_SEED_RELPATHS = (
    _REAL_DOE_MANIFEST_RELPATH,
    _REAL_DOE_CROSS_REPO_MEMO_SCHEMA_RELPATH,
    # dispatch.emit's plan route refuses to emit without an execute-review stage.
    os.path.join("coordinator", "contract", "review-roster-fragment.json"),
    os.path.join("coordinator", "schemas", "review-stage.schema.json"),
)


def _real_doe_seed_source(relpath: str) -> str:
    """Locate one seed file inside ``_REAL_CONTENT_ROOT``, tolerant of BOTH
    layouts, and return its absolute path ("" when absent).

    The private content checkout keeps these under ``coordinator/…``; the
    published `coordinator-claude` mirror ships them FLAT at its repo root,
    and that mirror is what a cloud container registers as `repos.content_root`
    — so `resolve_content_root()` legitimately hands back a flat root there.
    `coordinator/bin/lib/coordinator_registry.py::_mp_candidate_manifest_path`
    already probes both arms for exactly this reason; hardcoding only the
    ``coordinator/`` arm here made the stub builder blind to the flat mirror,
    returned "" from `_build_stub_content_root`, and left the quarantined HOME
    with no content-root pointer at all — so every test that loads a
    `coordinator/bin/` CLI died at import on the registry's install-integrity
    `FileNotFoundError`, which is the failure this whole seeding path exists
    to prevent.

    The STUB is always written in the canonical ``coordinator/…`` layout
    whatever the source layout was: `content_root()`-anchored readers join that
    shape, and the registry prober accepts it on both arms.
    """
    if not _REAL_CONTENT_ROOT:
        return ""
    candidates = [relpath]
    head, _, tail = relpath.partition(os.sep)
    if head == "coordinator" and tail:
        candidates.append(tail)
    for candidate in candidates:
        path = os.path.join(_REAL_CONTENT_ROOT, candidate)
        if os.path.isfile(path):
            return path
    return ""


def _build_stub_content_root(base_dir: str) -> str:
    """Build a throwaway content-checkout STUB under ``base_dir`` and return its path.

    Copies only the explicitly named files quarantined tests actually need
    to READ — listed in ``_STUB_DOE_SEED_RELPATHS`` above — out of the real
    checkout captured by ``_capture_real_content_root``. Nothing else from the
    real repo is copied or referenced. A file earns a place in that tuple
    only when a quarantined test genuinely reads it from the content side, added
    deliberately one at a time — this must never become a whole-tree copy.

    This is the fix for a P1: seeding the REAL content path into a
    quarantined test's content-root pointer made the manifest READ succeed,
    but ``coordinator_registry.py::content_root()`` is also the documented anchor
    other call sites join WRITE targets onto (``state/lessons-outbox``,
    ``state/improvement-queue``) — so any quarantined test that reached a
    ``content_root()``-anchored write path without its own override could write
    into the LIVE sibling repo, the exact corruption class this fixture
    exists to prevent. Pointing at a stub instead keeps the needed reads
    working while making every write land inside the throwaway quarantine
    dir — strictly more isolation than tests had before the real path was
    ever seeded (``16e1c220c``), and strictly less exposure than the real
    repo. That "strictly less exposure" rationale is why the seed set stays
    an explicit named tuple rather than a directory copy: every additional
    file widens the exposure the stub was built to shrink.

    Returns "" if the real content root or the REGISTRY MANIFEST cannot be
    located, mirroring ``_capture_real_content_root``'s graceful degradation —
    callers must treat an empty return the same as "nothing to seed". The
    manifest is deliberately load-bearing rather than one seed among equals:
    a stub carrying schemas but no registry resolves ``content_root()`` into a
    tree that fails its read later and further away, which is worse than
    degrading here. Any OTHER missing seed file is skipped, not fatal — it
    surfaces as its own reader's ENOENT, naming the file it wanted.
    """
    if not _REAL_CONTENT_ROOT:
        return ""
    if not _real_doe_seed_source(_REAL_DOE_MANIFEST_RELPATH):
        return ""

    import shutil

    stub_root = os.path.join(base_dir, "coordinator-content-repo-stub")
    for relpath in _STUB_DOE_SEED_RELPATHS:
        real_path = _real_doe_seed_source(relpath)
        if not real_path:
            continue
        stub_path = os.path.join(stub_root, relpath)
        os.makedirs(os.path.dirname(stub_path), exist_ok=True)
        shutil.copyfile(real_path, stub_path)

    os.makedirs(os.path.join(stub_root, "coordinator", "bin"), exist_ok=True)

    return stub_root


@pytest.fixture(autouse=True)
def _low_disk_never_messages_real_sessions(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """On a low-disk box any idle tick or watch poll would alert every live session. The two
    modules named here fake the send and the session registry themselves."""
    if request.node.path.name in ("test_low_disk.py", "test_idle_tick_low_disk.py"):
        return
    from coordinator_core.group_em import low_disk

    monkeypatch.setattr(low_disk, "fan_out", lambda alert, *, source, exclude=frozenset(): threading.Thread())


@pytest.fixture(autouse=True)
def _auto_resume_date_and_memory_off(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fixture runs carry old dates, and the box's free memory changes while a suite runs. Tests marked `auto_resume_live`
    judge both for real; the holds are never stubbed."""
    if request.node.get_closest_marker("auto_resume_live"):
        yield
        return
    from coordinator_core.ops.dispatch_emit import auto_resume_gate

    # trap: asking for `monkeypatch` here undoes a test's own patches (os.name) only after the registry check at teardown.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(auto_resume_gate, "too_old", lambda *_: False)
        patch.setattr(auto_resume_gate, "list_due", lambda now: False)
        patch.setattr(auto_resume_gate, "admit", lambda run_id: None)
        yield


@pytest.fixture(autouse=True)
def _unreached_recipients_forgotten() -> Iterator[None]:
    yield
    if (unreached := sys.modules.get("coordinator_core.agent_pipe.unreached")) is not None:
        unreached.reset()


@pytest.fixture(autouse=True)
def _latency_rows_written_at_once_again() -> Iterator[None]:
    """A test that boots a server in this process hands its rows to a thread; the next test reads its rows at once."""
    yield
    if (op_latency := sys.modules.get("coordinator_core.telemetry.op_latency")) is not None:
        op_latency._DEFERRED = None


@pytest.fixture(autouse=True)
def _forwarder_selfheal_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """`hooks.sweep_boot` self-heals `<settings-home>/bin` forwarders; a test that
    runs the handler must opt in (``monkeypatch.delenv``) rather than inherit a write."""
    monkeypatch.setenv("COORDINATOR_FORWARDER_SELFHEAL_OFF", "1")


@pytest.fixture(autouse=True)
def _stop_disk_sweep_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test that runs the Stop op starts a real disk sweep."""
    monkeypatch.setenv("COORDINATOR_HOOK_STOP_DISK_BUDGET_SWEEP_DISABLED", "1")


def _per_test_dir(request, tmp_path_factory, name: str) -> Path:
    # Trap: an autouse mktemp outlives its test, and a session that ends red or killed keeps
    # every one (pytest prunes only on all-pass) -- ~240 KB/test, 75 GB on C: across runs.
    path = tmp_path_factory.mktemp(name)
    request.addfinalizer(lambda: _rmtree_with_real_open(path))
    return path


def _rmtree_with_real_open(path: Path) -> None:
    # Trap: finalizers run before the test's monkeypatch is undone, and rmtree calls
    # `os.open(..., dir_fd=)`, which a test-patched `os.open` need not accept.
    patched = os.open
    os.open = _REAL_OPEN
    try:
        shutil.rmtree(path, ignore_errors=True)
    finally:
        os.open = patched


@pytest.fixture(autouse=True)
def _real_home_tripwire(request):
    # trap: coordinator/bin/tests replaces _isolate_settings_home, so restore opt-ins here.
    if request.node.get_closest_marker("real_home"):
        with pytest.MonkeyPatch.context() as mp:
            for key, value in _INHERITED_HOST_HOMES.items():
                if key not in os.environ:
                    mp.setenv(key, value)
            yield
        return
    yield from _setup_test_guard.real_home_tripwire(request)


@pytest.fixture(autouse=True)
def _isolate_settings_home(request, tmp_path_factory):
    yield from _setup_test_guard.isolate_settings_home(request, tmp_path_factory)


_FILE_MANAGER_BINARIES = frozenset({"open", "explorer", "xdg-open"})


def _file_manager_argv0(args) -> str:
    """The file-manager binary a spawn would launch ("" when it is not one): argv[0] basename, or a shell string's first token."""
    import os.path as _osp  # noqa: PLC0415
    import shlex  # noqa: PLC0415

    if isinstance(args, (str, bytes, os.PathLike)):
        text = os.fsdecode(args)
        try:
            first = shlex.split(text, posix=os.name != "nt")[0]
        except (ValueError, IndexError):
            return ""
    else:
        try:
            first = os.fsdecode(next(iter(args)))
        except (StopIteration, TypeError):
            return ""
    name = _osp.basename(first.replace("\\", "/")).lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name if name in _FILE_MANAGER_BINARIES else ""


@pytest.fixture(autouse=True)
def file_manager_spawns():
    """Tripwire: a spawn of open, explorer or xdg-open (or os.startfile) raises instead of launching and fails the test at teardown.

    Yields the recorded attempts; a test that provokes the tripwire on purpose asserts on and clears the list.
    A test that replaces subprocess.Popen wholesale never reaches this patch, so a mocked launch stays legal.
    """
    import subprocess  # noqa: PLC0415

    hits: list[str] = []
    real_init = subprocess.Popen.__init__

    def guarded_init(self, args, *a, **kw):
        name = _file_manager_argv0(args)
        if name:
            hits.append(f"subprocess spawn of {name}: {args!r}")
            raise AssertionError(f"test spawned a file manager ({name}); gate the launch or mock subprocess.Popen: {args!r}")
        return real_init(self, args, *a, **kw)

    def guarded_system(command):
        name = _file_manager_argv0(command)
        if name:
            hits.append(f"os.system of {name}: {command!r}")
            raise AssertionError(f"test spawned a file manager ({name}) via os.system: {command!r}")
        return real_system(command)

    def guarded_startfile(path, *a, **kw):
        hits.append(f"os.startfile: {path!r}")
        raise AssertionError(f"test called os.startfile({path!r}), which opens a file manager or viewer")

    real_system = os.system
    missing = object()
    real_startfile = getattr(os, "startfile", missing)
    subprocess.Popen.__init__ = guarded_init
    os.system = guarded_system
    os.startfile = guarded_startfile
    try:
        yield hits
    finally:
        subprocess.Popen.__init__ = real_init
        os.system = real_system
        if real_startfile is missing:
            del os.startfile
        else:
            os.startfile = real_startfile
    assert not hits, "file-manager launch attempted during the test: " + "; ".join(hits)


@pytest.fixture(autouse=True)
def _quarantine_real_home(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """Redirect every home-resolution env var into a per-test throwaway dir.

    Autouse at the suite root, so it is instantiated before any package-local
    autouse fixture and before the test body. Fixture ORDERING alone does not
    guarantee a later override wins, though: on Windows, ``expanduser``/
    ``Path.home()`` consult ``USERPROFILE`` (then ``HOMEDRIVE``+``HOMEPATH``)
    before ``HOME``, so a test that subsequently sets only ``HOME`` does NOT
    win there — it silently keeps resolving into this fixture's quarantine
    dir, because ``USERPROFILE`` is still set. Use
    ``coordinator_core.testing.home_sandbox.sandbox_home``, which sets every
    variable the running platform consults (including ``USERPROFILE`` and
    clearing ``HOMEDRIVE``/``HOMEPATH``), whenever a test needs to *name* and
    assert against its own sandboxed home rather than merely inherit this
    fixture's throwaway one.

    Opt out with ``@pytest.mark.real_home`` when a test is a parity oracle
    against the LIVE tree — e.g. the emit-parity suite resolves the real
    coordinator root through the machine-local registry, and quarantining its
    home turns a meaningful comparison into a ``RuntimeError: coordinator root
    not found``. Use the marker sparingly and only for read-only oracles: it
    hands the test the real home back, so anything that WRITES under it can
    corrupt live machine config — which is the bug this fixture exists to stop.
    """
    if not request.node.get_closest_marker("real_machine_mutation"):
        monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")

    # Same shape as `warm-runtime-base` below: the engine data root defaults to
    # `%LOCALAPPDATA%`, which the HOME/USERPROFILE quarantine does not cover, so a
    # `real_home` oracle reaching an anchor or cache write would land in the
    # operator's real data dir. Redirects a data dir, not the home, so it is safe
    # above the `real_home` return.
    monkeypatch.setenv(
        "MACHINE_LOCAL_PATHS_ENGINE_DATA_ROOT",
        str(_per_test_dir(request, tmp_path_factory, "engine-data-root")),
    )

    if request.node.get_closest_marker("real_home"):
        return None

    # Native sessions are real operator identity, just like the real home. Unit
    # fixtures must supply their own values rather than inherit the Codex/agy/grok
    # session running pytest (which can otherwise claim test writes as live work).
    for name in _HOST_HOME_KEYS + (
        "COORDINATOR_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "GROK_SESSION_ID",
        "MUSE_SESSION_ID", "COORDINATOR_AGENT_VENDOR", "COORDINATOR_AGENT_MODEL", "COORDINATOR_AGENT_SESSION",
        "ANTIGRAVITY_APP_DATA_DIR", "AGY_BRAIN_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    # So is the box: a cloud session's marks change whose repository a request means, what a run may write and when a
    # session compacts, and its injected git config reaches every git child. A test of the cloud sets them itself.
    for name in (
        "CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID", "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE",
    ):
        monkeypatch.delenv(name, raising=False)
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("remote_"):
        monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT")
    for name in [k for k in os.environ if k == "GIT_CONFIG_COUNT" or k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))]:
        monkeypatch.delenv(name)

    if _REAL_SETTINGS_HOME:
        from coordinator_core import _settings_home as _settings_home_mod

        monkeypatch.setenv(_settings_home_mod.FORBID_REAL_SETTINGS_HOME_ENV, _REAL_SETTINGS_HOME)

    quarantine = _per_test_dir(request, tmp_path_factory, "home-quarantine")
    monkeypatch.setenv("HOME", str(quarantine))
    monkeypatch.setenv("USERPROFILE", str(quarantine))
    # HOMEDRIVE+HOMEPATH are expanduser's second Windows tier; leaving them set
    # would let the real profile back in whenever USERPROFILE is deleted.
    monkeypatch.delenv("HOMEDRIVE", raising=False)
    monkeypatch.delenv("HOMEPATH", raising=False)
    # COORDINATOR_SETTINGS_HOME is checked by `_settings_home.settings_home()`
    # AHEAD of every home var, so leaving it set defeats this whole fixture on
    # any box that exports it: the durable content-root pointer rung, the machine-local
    # registry rung, and the engine-build path all keep reading the operator's
    # LIVE settings tree no matter what home a test then sets. Measured
    # 2026-09-06 across eleven test files: 58 failures with it set, 1 with it
    # unset -- and every one of those 57 was a test silently measuring a
    # different branch than its own name claimed, which is worse than a red.
    # This is not a new policy, it is the gap the fixture already assumes shut:
    # it seeds a stub pointer at
    # `<quarantine>/.coordinator-claude-settings/machine-local/.coordinator-content-root`,
    # which only anything reads if settings-home resolves INTO the quarantine.
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)

    # trap: the user site derives from HOME, so a quarantined HOME hides user-site packages from every child,
    # including engine spawns that replace PYTHONPATH. Pinning the user base keeps them importable; it restores
    # no real-HOME file access.
    if _REAL_USER_BASE:
        monkeypatch.setenv("PYTHONUSERBASE", _REAL_USER_BASE)

    monkeypatch.setenv("GIT_AUTHOR_NAME", "coordinator-test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "coordinator-test@invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "coordinator-test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "coordinator-test@invalid")

    # Second consequence of hiding ~/.gitconfig, same shape as the identity one
    # above but with a GUI blast radius. Git for Windows ships no `man.exe`, so
    # `git <verb> --help` resolves `help.format` to `web` and hands off to
    # `git-web--browse`, which LAUNCHES THE OPERATOR'S DEFAULT BROWSER at a local
    # `git-<verb>.html`. The operator's global mitigation for that (the
    # help.format/web.browser/browser.noop.cmd triple) lives in ~/.gitconfig --
    # which this fixture has just made invisible. Measured on 2026-08-07: with
    # the quarantine applied, `git config --get web.browser` answers empty/rc=1
    # on a box where the global triple is set, so the suite runs UNPROTECTED and
    # any test shelling out to `git <verb> --help` sprays browser tabs (observed:
    # dozens a minute from the bash-guard alternative-liveness gate).
    # Carried as a gitconfig INSIDE the quarantined HOME, never as GIT_CONFIG_*
    # env: process env reaches every git child, a real repo's included, and
    # trips env-config gates (`ask_stage._config_forces_git`). A test that
    # re-points HOME itself leaves this file behind; it then owns its git config.
    # `browser.noop.cmd` is `eval`-ed by `git-web--browse`, so its value must
    # stay free of shell metacharacters -- a parenthesis is a hard syntax error.
    # TRAP: a global commit.gpgsign=true makes every temp-repo seed `git commit`
    # exit 128; the quarantine gitconfig pins signing off.
    (quarantine / ".gitconfig").write_text(
        "[help]\n\tformat = web\n"
        "[web]\n\tbrowser = noop\n"
        "[browser \"noop\"]\n\tcmd = echo not-opening-browser-for:\n"
        "[commit]\n\tgpgsign = false\n"
        "[tag]\n\tgpgsign = false\n"
        "[gc]\n\tauto = 0\n"
        "[maintenance]\n\tauto = false\n",
        encoding="utf-8",
    )

    # Belt-and-braces companion to the HOME/USERPROFILE quarantine above: this
    # fixture redirects the FILESYSTEM a test writes into, but a 2026-07-28
    # incident showed at least one production call site mutates real MACHINE
    # STATE (Windows `HKCU\Environment` PATH, via `[Environment]::
    # SetEnvironmentVariable`) keyed on a caller-supplied path rather than on
    # HOME — a sandboxed home does not, by itself, stop that write. Disable
    # the whole class suite-wide rather than relying on every such call site
    # independently deriving the same temp-path heuristic correctly. See
    # `coordinator_core.install.substrate._refuse_machine_mutation`.
    # SET ABOVE the `real_home` opt-out, not here -- see the comment at the top
    # of this fixture for why the two must not be granted together.

    # Same shape, second surface: the warm engine's runtime base is
    # `%LOCALAPPDATA%`, which the HOME/USERPROFILE quarantine above does not
    # touch. Warm tests pass a `tmp_path` as `engine_root` believing that
    # isolates them; it varies only `svc_dir`'s clone-hash component, so each
    # run minted a fresh REAL directory under
    # `%LOCALAPPDATA%/coordinator/warm/` and populated it with breadcrumb and
    # telemetry fixtures nothing ever removed (measured 2026-08-20 on the
    # authoring box: 1027 clone-key directories, 244 holding synthetic fixture
    # content). Redirect the base itself -- per-test, so two tests still get
    # distinct trees, and suite-wide rather than in a warm-local conftest so a
    # future writer anywhere under `coordinator_core/` inherits the isolation
    # instead of rediscovering the defect.
    #
    # SHORT ON POSIX, AND THAT IS NOT A TIDINESS PREFERENCE -- it is the whole
    # `sun_path` budget. A unix socket address is capped at 104 bytes on macOS
    # (`election.SUN_PATH_MAX_BYTES` holds the line at 100), and the quarantine
    # above is ~90 bytes deep before `warm-runtime-base/coordinator/warm/
    # <16-hex-clone-hash>/<token>.sock` is appended: measured 160-175 bytes.
    # `election.socket_path` then raises `SocketPathTooLongError` -- correctly,
    # by its own docstring, "rather than left to bind(), which reports it as an
    # unexplained OSError" -- during the warm client's PREAMBLE, before any test
    # body's monkeypatched seam is reached. 31 tests across six files failed
    # that way on every POSIX box, each reporting some downstream puzzle (a
    # `None` result, an IndexError on an empty list) rather than the cause.
    #
    # Fixed HERE rather than in each file, because here is where the length
    # comes from. Six files had grown their own copy of the same short-base
    # fixture before this landed; they are deleted with it. A future warm test
    # written anywhere under `coordinator_core/` inherits a usable base instead
    # of rediscovering the defect -- the same argument this fixture's own
    # comment above already makes for putting the isolation suite-wide.
    #
    # Windows keeps the quarantine path unchanged: named pipes have no
    # `sun_path` equivalent, `%TEMP%` is not `/tmp`, and there is no defect to
    # fix there.
    from coordinator_core.warm import breadcrumb as _warm_breadcrumb

    if os.name == "nt":
        _warm_base = quarantine / "warm-runtime-base"
    else:
        from coordinator_core import temp_layout as _temp_layout

        # Short on purpose (sun_path caps near 104 bytes): a child of the real /tmp, not the
        # managed layout and not the suite's deep Temp redirect.
        _warm_base = _temp_layout.mkdtemp_in("cwrb", "/tmp")

        def _drop_warm_base() -> None:
            try:
                rmtree_or_raise(_warm_base, label="conftest warm runtime base")
            except CloneTeardownLeak:
                raise
            except Exception:  # noqa: BLE001 -- see above
                for parent, dirnames, filenames in _REAL_WALK(_warm_base, topdown=False):
                    for name in filenames:
                        try:
                            _REAL_UNLINK(_REAL_JOIN(parent, name))
                        except OSError:
                            pass
                    for name in dirnames:
                        try:
                            _REAL_RMDIR(_REAL_JOIN(parent, name))
                        except OSError:
                            pass
                try:
                    _REAL_RMDIR(_warm_base)
                except OSError:
                    pass

        request.addfinalizer(_drop_warm_base)

    monkeypatch.setenv(_warm_breadcrumb.RUNTIME_BASE_ENV, str(_warm_base))
    # invariant: whatever warm process a test starts in this base ends with this pytest process, also when it is killed.
    from coordinator_core.warm.starter_watch import starter_env as _starter_env

    for _name, _value in _starter_env().items():
        monkeypatch.setenv(_name, _value)

    # Make the throwaway home a FAITHFUL home rather than an empty one for the
    # one read the quarantine would otherwise break outright: the content-root
    # pointer that `coordinator_registry`'s import-time manifest bootstrap
    # resolves through (see `_capture_real_content_root` above for the mechanism).
    # Seeded as a FILE inside the quarantine, not as a `REPO_CONTENT_ROOT` env
    # override: the env route outranks the machine-local registry in the
    # ratified DR-071 precedence and would silently mask the rung a test is
    # exercising, whereas the pointer file sits at the same rung a real install
    # populates and leaves that precedence intact. Read-only plumbing — it
    # restores no write access to the real home, so it does not reopen the
    # live-machine-config-corruption hole this fixture exists to close.
    #
    # The pointer value itself is a THROWAWAY STUB (`_build_stub_content_root`),
    # never `_REAL_CONTENT_ROOT`. Seeding the real path here made the manifest
    # read succeed but ALSO made `content_root()` — the documented join-anchor
    # other call sites use for WRITE targets (`state/lessons-outbox`,
    # `state/improvement-queue`) — resolve to the live sibling checkout, so a
    # quarantined test reaching a `content_root()`-anchored write path without its
    # own override could corrupt the real repo: exactly the class of bug this
    # fixture exists to prevent. The stub carries only a copy of the one file
    # a manifest read needs, so reads still succeed and every write instead
    # lands inside this test's own throwaway quarantine directory.
    #
    # Both locations are written because a real install carries both and the
    # reader (`coordinator_core.content_root.read_pointer_files`) tries them in
    # this order: `${settings-home}/machine-local/.coordinator-content-root`
    # (durable, DR-072) then `${CLAUDE_HOME:-$HOME}/.claude/.coordinator-content-root`
    # (fallback). Seeding only the first would leave any test that redirects
    # COORDINATOR_SETTINGS_HOME on its own back at an unresolvable pointer.
    stub_content_root = _build_stub_content_root(str(quarantine))
    if stub_content_root:
        for pointer in (
            quarantine / ".coordinator-claude-settings" / "machine-local" / ".coordinator-content-root",
            quarantine / ".claude" / ".coordinator-content-root",
        ):
            pointer.parent.mkdir(parents=True, exist_ok=True)
            pointer.write_text(stub_content_root + "\n", encoding="utf-8")

    # Seed the quarantined machine-local registry the same way a real
    # installation does, READ-ONLY from the real settings home (same capture-
    # before-quarantine discipline as `_REAL_CONTENT_ROOT` above): copy the
    # real `repos.agent_klabauter` engine registration into the quarantine's
    # `machine-local/registry.local.toml`. Without it, the HOME quarantine
    # makes the box look UNINSTALLED — `coordinator_engine_root_with_class()`
    # (engine_root.py, wrapping coordinator/lib/resolve-agent-klabauter) falls through
    # the empty registry rung and refuses per PM ruling 2026-11-05 (a agent-klabauter
    # tree is never an engine root; only a stamped root qualifies) — so the
    # install-substrate tests measure a refusal instead of the mechanism they
    # name. Only the single registration key is carried, and only when the
    # registered path is a stamped engine root in the real registry's own
    # terms; if the real registry lacks the key or the path is unstamped,
    # seed nothing and the tests get today's (refusal) behavior. Read-only:
    # this writes inside the quarantine only, never the real tree.
    if _REAL_SETTINGS_HOME:
        _real_registry_local = (
            Path(_REAL_SETTINGS_HOME) / "machine-local" / "registry.local.toml"
        )
        try:
            import tomllib as _tomllib

            with _real_registry_local.open("rb") as _fh:
                _real_flat = _flatten_registry_for_seed(_tomllib.load(_fh))
        except (OSError, ValueError, ImportError):
            _real_flat = {}
        _seed_engine = _real_flat.get("repos.agent_klabauter", "")
        _seed_root = Path(_seed_engine) if _seed_engine else None
        if _seed_root and _seed_root.is_dir() and (_seed_root / "coordinator_core").is_dir():
            try:
                _stamped = (_seed_root / "coordinator_core" / "_engine_stamp").stat().st_size > 0
            except OSError:
                _stamped = False
            if _stamped:
                _registry_seed = (
                    quarantine / ".coordinator-claude-settings" / "machine-local" / "registry.local.toml"
                )
                _registry_seed.parent.mkdir(parents=True, exist_ok=True)
                _registry_seed.write_text(
                    '# Seeded by the root conftest HOME-quarantine: mirrors the one\n'
                    '# real-install engine registration (repos.agent_klabauter) so the\n'
                    '# quarantined box does not look uninstalled to the engine-root\n'
                    '# resolution ladder. Never written back to the real tree.\n'
                    f'"repos.agent_klabauter" = {json.dumps(str(_seed_root))}\n',
                    encoding="utf-8",
                )

    override_doc_src = Path(__file__).resolve().parent.parent / "docs" / "reference" / "guard-override-keys.md"
    if override_doc_src.is_file():
        override_doc_dst = (
            quarantine
            / ".coordinator-claude-settings"
            / "coordinator-claude"
            / "docs"
            / "wiki"
            / "guard-override-keys.md"
        )
        override_doc_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(override_doc_src, override_doc_dst)

    # Per-test fixture: seed only the index, the one file `routes_index_reachable` probes.
    routes_index_src = Path(__file__).resolve().parent.parent / "docs" / "reference" / "guard-routes" / "README.md"
    if routes_index_src.is_file():
        routes_index_dst = (
            quarantine / ".coordinator-claude-settings" / "coordinator-claude" / "docs" / "wiki" / "guard-routes" / "README.md"
        )
        routes_index_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(routes_index_src, routes_index_dst)

    # The seeds above use the legacy directory name; the "still the legacy" notice is about a real box, not this one.
    from coordinator_core import _settings_home as _seeded_settings_home

    monkeypatch.setattr(
        _seeded_settings_home, "_LEGACY_FALLBACK_WARNED",
        {str(quarantine / _seeded_settings_home.LEGACY_SETTINGS_DIR_NAME)},
    )

    # Trap: a test body's `monkeypatch.undo()` reverts every patch above and hands back the
    # real home (route 3: `test_submit_engine_ask` minted run ids into the real engine-records).
    # Re-pin the home vars after any body-time undo; teardown's own undo must not re-pin.
    _home_pins = {
        k: os.environ.get(k)
        for k in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "COORDINATOR_SETTINGS_HOME",
                  "_COORDINATOR_TEST_FORBID_REAL_SETTINGS_HOME")
    }
    _undo_live = [True]
    _plain_undo = monkeypatch.undo

    def _undo_keeping_home() -> None:
        _plain_undo()
        if _undo_live[0]:
            for key, value in _home_pins.items():
                if value is None:
                    monkeypatch.delenv(key, raising=False)
                else:
                    monkeypatch.setenv(key, value)

    monkeypatch.undo = _undo_keeping_home
    request.addfinalizer(lambda: _undo_live.__setitem__(0, False))

    return quarantine


@pytest.fixture(autouse=True)
def _fence_real_registry_writes():
    """No test reaches the operator's real registry.

    Trap: a fake install path and a cleared kill switch are not a sandbox —
    `_win_user_path_prepend` once replaced a real HKCU PATH with a fixture path
    and `claude` stopped launching. A test that needs the write path installs
    its own fake `winreg` (or monkeypatches these names after this fixture).
    Trap: this uses a private MonkeyPatch, never the shared `monkeypatch`
    fixture. The root conftest re-exports it to every testpath, so requesting
    `monkeypatch` here would instantiate it ahead of coordinator/bin's
    settings-home tripwire, whose teardown would then see env edits not yet
    unwound.
    """
    try:
        import winreg
    except ImportError:
        yield
        return

    def _refuse(*_a, **_k):
        raise AssertionError("test reached a real winreg write; inject a fake winreg")

    with pytest.MonkeyPatch.context() as mp:
        for name in ("SetValue", "SetValueEx", "DeleteValue", "DeleteKey", "DeleteKeyEx", "CreateKey", "CreateKeyEx"):
            if hasattr(winreg, name):
                mp.setattr(winreg, name, _refuse)
        yield


@pytest.fixture(autouse=True)
def _reset_foreign_repo_probe_memo():
    from coordinator_core.git_scope import reset_foreign_repo_probe_memo

    reset_foreign_repo_probe_memo()
    yield
    reset_foreign_repo_probe_memo()


@pytest.fixture(autouse=True)
def _isolate_advisory_dedupe_gitdir(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Point the per-session advisory dedupe store at a per-test directory.

    Tests dispatch with a fixed fake ``cwd`` and session id; when that ``cwd``
    resolves to a real ``.git`` on the box the dedupe markers persist across
    runs and silence a later run's first advisory.
    """
    import sys

    # Patch only when a test already paid for the heavy `dispatch` import;
    # forcing it here would tax every suite that never touches guards.
    if "coordinator_core.bash_guards.dispatch" not in sys.modules:
        return
    dispatch = importlib.import_module("coordinator_core.bash_guards.dispatch")
    store = _per_test_dir(request, tmp_path_factory, "advisory_dedupe_gitdir")
    monkeypatch.setattr(dispatch, "_resolve_gitdir_for_dedupe", lambda cwd: store)


@pytest.fixture(autouse=True)
def _reset_engine_root_process_state():
    """Give every test a cold ``engine_root`` module state.

    ``coordinator_engine_root`` memoizes its Rung 1.5/Rung 2 answer process-scope
    on ``_registry_mtime_pair``, and the sibling gate/shim/advisory caches in the
    same module are interpreter-lifetime too. That is right for a hook process
    that resolves once and exits, and wrong for a suite where nearly every test
    points ``COORDINATOR_SETTINGS_HOME`` at its own registry-less ``tmp_path`` --
    those all collapse to the SAME memo key, so the first test to resolve a root
    answers for every later test in the worker.

    Measured 2026-08-25 rather than assumed: ``tests/test_two_axis_env_export.py``
    and ``ops/test_render_template_tree.py`` both pass alone and both fail in the
    tier, and ``test_engine_root.py``'s own fall-through case was served a stale
    pointer value by an earlier test in its file. Order-dependence, not a resolver
    defect -- the module already ships every one of these as a named reset seam.

    Same shape and same reason as ``_reset_foreign_repo_probe_memo`` above, and
    unconditional for the same reason: this is process state, not home state.
    """
    from coordinator_core import engine_root

    def _cold() -> None:
        for seam in (
            "_reset_root_memo",
            "_reset_gate_memo",
            "_reset_shim_cache",
            "_reset_skew_advisory",
            "_reset_engine_root_env_advisories",
            "_reset_locator_axis_advisories",
        ):
            fn = getattr(engine_root, seam, None)
            if fn is not None:
                fn()

    _cold()
    yield
    _cold()


# ---------------------------------------------------------------------------
# os.environ leak guard (2026-07-21 interpreter-global-state sweep)
# ---------------------------------------------------------------------------
#
# Several production modules in this package are faithful ports of bash scripts where a
# bare `export` was correct because the process was about to exit. As an IMPORTED Python
# module the same write persists for the life of the interpreter — one shared interpreter
# across thousands of tests, plus inheritance into every `subprocess.run` child's env.
# Cluster fixed in 048d8acc; this fixture is the backstop that keeps it from recurring.
#
# The per-module cache-reset fixtures (the content-root resolver test's _clean_env,
# test_deliverable_rollup.py::_reset_central_root_memo) own the deliberate
# interpreter-lifetime MEMOS we kept; queue_append's cache is path-keyed so it needs no
# reset. Those live beside their tests on purpose — this conftest guard is only the
# catch-all for env WRITES no reset seam can anticipate.

# Env vars the pytest harness itself owns and rewrites between phases. Excluded from the
# comparison rather than from the snapshot, so a test that sets one for real still cannot
# hide behind the exclusion.
#   PYTEST_CURRENT_TEST — pytest rewrites this on every setup/call/teardown transition,
#   so it differs between the pre-test and post-test snapshot of EVERY test.
_HARNESS_OWNED_ENV_KEYS = frozenset({"PYTEST_CURRENT_TEST"})


_ENVIRON_BEFORE: dict[str, dict[str, str]] = {}


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item: pytest.Item):
    _ENVIRON_BEFORE[item.nodeid] = {
        k: v for k, v in os.environ.items() if k not in _HARNESS_OWNED_ENV_KEYS
    }
    return (yield)


def _fail_on_environ_leak(request_item: pytest.Item, before: dict[str, str]) -> None:
    """FAIL any test that leaves ``os.environ`` modified — do not silently restore.

    Why not just restore
    --------------------
    Restoring would make the suite green and hide the defect, which is precisely how the
    original leak survived: production resolvers were exporting env vars as a side effect
    of being CALLED, and every downstream failure pointed at an innocent victim test (a
    ``AGENT_KLABAUTER_ROOT`` resolution error three files away) rather than the resolver that
    dirtied the environment. The signal IS the deliverable here. This fixture names the
    offending test in its own failure, so the report points at the cause not the casualty.

    Why the existing autouse ``monkeypatch`` is not enough
    ------------------------------------------------------
    ``monkeypatch`` (used by ``_quarantine_real_home`` above, and by hundreds of tests)
    reverts only what IT set — ``monkeypatch.setenv``/``delenv`` record an undo entry at
    call time. A write performed by the code under test via a plain
    ``os.environ[...] = ...`` was never recorded by monkeypatch and therefore survives
    teardown untouched. That is exactly the gap the 2026-07-21 cluster escaped through: the
    tests were disciplined; the production code was not.

    Ordering: the baseline is taken before any fixture sets up and compared after every
    fixture (monkeypatch included) has torn down, so fixture order cannot move it.

    Opt out with ``@pytest.mark.allow_environ_leak`` — reserved for tests that deliberately
    assert on process-wide env mutation. Adding a marker is a doctrine decision, not a way
    to silence a red test: if production code dirtied the environment, fix the production
    code.
    """
    if request_item.get_closest_marker("allow_environ_leak"):
        return

    after = {k: v for k, v in os.environ.items() if k not in _HARNESS_OWNED_ENV_KEYS}

    if before == after:
        return

    added = sorted(k for k in after if k not in before)
    removed = sorted(k for k in before if k not in after)
    changed = sorted(k for k in before if k in after and before[k] != after[k])

    details = []
    if added:
        details.append("  set:     " + ", ".join(f"{k}={after[k]!r}" for k in added))
    if removed:
        details.append("  deleted: " + ", ".join(f"{k} (was {before[k]!r})" for k in removed))
    if changed:
        details.append(
            "  changed: " + ", ".join(f"{k}: {before[k]!r} -> {after[k]!r}" for k in changed)
        )

    pytest.fail(
        f"os.environ leaked out of {request_item.nodeid}.\n"
        + "\n".join(details)
        + "\n\nThis test (or the production code it exercised) mutated the process "
        "environment without restoring it. An interpreter-global env write persists for "
        "the rest of the session and is inherited by every subprocess a later test spawns, "
        "so the damage surfaces as an unrelated test failing.\n"
        "Fix the WRITE, not this fixture: scope it with "
        "`coordinator_core.install._shared.env_overlay` (or a local contextmanager) if "
        "production code needs the value in-process, or use `monkeypatch.setenv` if it is "
        "the test's own setup.",
        pytrace=False,
    )


# ---------------------------------------------------------------------------
# Dispatch-axis stamp gate opt-in (state/handoffs/2026-08-21_103635_reaching-
# the-warm-engine.md) — this suite imports and dispatches against the LIVE,
# unstamped tree by design (that is the entire point of a test suite), so it
# is one of the two sanctioned callers of `ipc.allow_unstamped_dispatch` named
# in that function's own docstring. NOT an environment variable — see
# `_fail_on_environ_leak` above for why this suite treats an env-var-shaped
# opt-in as a defect class in its own right: it would be inherited by every
# subprocess a test spawns, silently disarming the gate in processes nobody
# intended. `pytest_configure` runs exactly once per session, before any test
# collects, so this is a single, visible, in-process declaration — not
# something a test can accidentally trigger or a later test can accidentally
# inherit from a DIFFERENT source. A test that wants to assert the REFUSAL
# itself flips `coordinator_core.ipc._unstamped_dispatch_allowed` off via
# `monkeypatch.setattr`, which reverts automatically at that test's own
# teardown — see `ipc.allow_unstamped_dispatch`'s own docstring.
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session", autouse=True)
def _checkout_head_fixture_knows_the_basetemp(tmp_path_factory: pytest.TempPathFactory) -> None:
    from coordinator_core.ops.dispatch_emit.tests._git_fixture import register_basetemp

    register_basetemp(tmp_path_factory.getbasetemp())


def pytest_configure(config: pytest.Config) -> None:
    _refuse_over_depth()
    node_starts.register(config)
    process_starts.register(config)
    # The repo-root conftest installs this too, but a session rooted at coordinator_core/pytest.ini never loads it.
    from coordinator_core.testing import early_exit_guard

    if not hasattr(config, "workerinput") and not early_exit_guard.installed():
        early_exit_guard.install(config)
        config.add_cleanup(early_exit_guard.uninstall)
    from coordinator_core.ipc import PYTEST_UNSTAMPED_DISPATCH_ENV, allow_unstamped_dispatch

    allow_unstamped_dispatch()
    # Spawned CLIs honour this only while pytest is running a test (see
    # `ipc.allow_unstamped_dispatch_under_pytest`); set here so it is part of
    # every test's environ baseline rather than reported as a leak.
    os.environ[PYTEST_UNSTAMPED_DISPATCH_ENV] = "1"


@pytest.fixture
def exercise_suspended_op(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import op_budget_suspension

    monkeypatch.setattr(op_budget_suspension, "SUSPENDED_OPS", {})
    return None


# ---------------------------------------------------------------------------
# Live session-hub litter guard
# ---------------------------------------------------------------------------
#
# Closes the class of defect commit c08e942e9 named ("two test-isolation
# defects that wrote outside the sandbox, and the seams that let them"), on the
# surface it did not cover: the real repo's own
# `.coordinator-local/coordinator-sessions/`. Measured 2026-08-26 — three directories in the
# LIVE hub carrying test-fixture names, minted by tests that resolved a repo
# root from the process cwd (the live repo) while taking their session id from
# a monkeypatched env var: `sess-1` and `sess-abc` (born 08-13, holding one
# `repo-identity-gate.log` each) and `altlive-probe` (born 08-17, holding one
# `overrides.log`). Both writers have since been taught not to MINT a session
# dir — `write_guards/guard_doctrine_surface_edits.py` returns unless the dir
# already exists, and `bash_guards/_override_log_path.py` routes to the
# `no-session` bucket instead — so those three kept receiving appends only
# because they already existed. This fixture closes the SYMPTOM for any future
# cause, which the two named fixes cannot: a guard that has to be remembered
# for each new writer is the guard that gets forgotten.
#
# Cost, measured on this box 2026-08-26 against the live 374-entry hub
# (`time.process_time`, k=1000): 0.26ms per `os.listdir`, so 0.52ms per test
# for the before/after pair — a non-recursive listing, no walk and no spawn.
# Same shape and same justification as
# `coordinator_core/install/conftest.py`'s repo-root litter guard, whose
# function-scoped-over-session-scoped reasoning applies here verbatim (a
# session-scoped snapshot would attribute litter to "somewhere in this run"
# and force a re-run under `-k` to localize it).
#
# The append check `_no_appends_into_preexisting_hub_litter` is session-scoped
# and costs, measured 2026-10-06 (`time.process_time`, k=1000) against a
# synthetic 385-dir hub (380 UUID dirs + 5 fixture-named dirs of 2 files each):
# 1.62ms per `_preexisting_hub_litter_mtimes` call -- listing plus stats of the
# 5-dir subset -- so ~3.2ms per pytest session for the before/after pair, and
# zero per test.
#
# NOT flaky under concurrent peers, which is the one thing this guard has to
# get right on a box running 50-70 sessions against this same tree: a peer
# session legitimately creates a directory here at any moment, so a new entry
# alone is never the assertion. A new entry is flagged only when it is BOTH
# absent from the harness session registry AND not UUID-shaped — a live peer's
# id is always a harness UUID, and every fixture name observed in the wild
# (`sess-1`, `sess-abc`, `altlive-probe`, `test-session-abc123`, `sess-msys-*`)
# is neither.
#
# Negative-spec:
#   - Does NOT detect, per test, an APPEND into a directory that already
#     existed: that needs a per-file stat of ~380 directories per test, which
#     this repo's brightline will not pay for. Two things close that half
#     instead. `_no_appends_into_preexisting_hub_litter` (below) checks once per
#     pytest session, over only the pre-existing non-UUID, non-registry dirs
#     (a handful, never the ~380), and names the dir but not the test -- run
#     with `-k` to localize. And `test_liveness.py::TestLiveSessionIdsCorpus` is
#     the standing backstop that enumerates any surviving fixture-named dir as
#     a phantom session, so a leak that outlives both is still caught there.
#   - Does NOT clean up what it flags. A test that leaks into the live hub is
#     broken and must fail loudly, not have its symptom swept.
#   - Considers DIRECTORIES ONLY. The hub also carries plain files that no
#     session owns -- `archive-terminal-handoffs.lock` was observed failing
#     this guard mid-run on 2026-08-26, attributed to whichever test happened
#     to straddle a peer's lock acquisition. A lock file is not a session
#     directory and can never be the leak this guard names.
#   - DOES now attribute a new DIRECTORY by recorded owner, closing the
#     wrong-owner half this spec previously deferred (`altlive-isolation-
#     fixture-session`, and `c7-cold-fwd-probe` observed 2026-08-26 21:40:54Z
#     mid-run and blamed on whichever test straddled it). The deferral said
#     "rather than solved with an mtime/pid heuristic", and that still holds:
#     what is read below is a write journal and the owning session's
#     `meta.json` stamp, neither a guess from timing. See `_dir_is_ours`.
#   - A dir with no `meta.json` is judged by the write witness
#     (`coordinator_core/testing/hub_witness.py`), not flagged for lacking a
#     stamp. In order: named in this process's journal (ours: fail); a foreign
#     `stable_pid` (peer: pass); the test started a child the witness cannot
#     see (fail); otherwise a peer's (pass). A child is unseen when its env
#     lacks the journal variable, its command line or cwd names the hub, its
#     program is neither Python nor git, git starts it and it is not git (a hook
#     or a `!` alias), or it is a Python child that never reported installing the
#     witness.
#   - Limits of the witness:
#       * a stampless peer entry landing while a test has an unseen child still
#         fails that test;
#       * an unseen child that outlives its test and writes later is not caught;
#       * a git hook or shell alias is an unseen child, as any shell is, even
#         when it never touches the hub;
#       * a git too old to write its trace2 events does not report the programs
#         it starts, so they are not seen;
#       * a write by an already-running warm server at a test's request counts
#         as a peer's, even under a `stable_pid` equal to our `CLAUDE_PID`; a
#         server the test starts is its child and is witnessed;
#       * the run-level guard reads only journalled entries, so an unseen
#         child's write outside every test's window is not caught.
#   - Lives HERE rather than in the repo-root `conftest.py` because
#     `coordinator_core/pytest.ini` wins as configfile for any invocation
#     whose path argument sits under `coordinator_core/`, which makes that
#     the rootdir and the root conftest unreachable — and this package is
#     where the leaking tests are. The root conftest re-exports the fixture
#     by name so the `coordinator/` testpaths are covered too.

import contextlib
import json
import uuid as _uuid

import pytest as _pytest

from coordinator_core.testing import hub_witness as _hub_witness


def _wire_hub_witness() -> str:
    """Point this process and its children at one journal directory; return our journal file.

    An inherited directory is kept: an xdist worker of the outer run takes the file
    named for its id; any other process, including a run nested under a test, keeps
    the inherited file. A new directory is removed by its creator, at interpreter exit.
    """
    inherited = os.environ.get(_hub_witness.FILE_ENV)
    if inherited and os.path.isdir(os.path.dirname(inherited)):
        # trap: report to the inherited file before renaming it, so the parent counts this child.
        _hub_witness.install(report=True)
        # trap: under a test, a nested run's worker id is not the outer run's.
        worker = None if os.environ.get("PYTEST_CURRENT_TEST") else os.environ.get("PYTEST_XDIST_WORKER")
        journal = os.path.join(os.path.dirname(inherited), worker) if worker else inherited
        os.environ[_hub_witness.FILE_ENV] = journal
        _hub_witness.install()
        return journal
    from coordinator_core import temp_layout
    from coordinator_core.session_hub_path import hub_for_common

    repo = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    directory = temp_layout.make_managed_temp_dir("hub-witness")
    journal = os.path.join(str(directory), os.environ.get("PYTEST_XDIST_WORKER") or "main")
    os.environ[_hub_witness.HUB_ENV] = str(hub_for_common(repo / ".git"))
    os.environ[_hub_witness.FILE_ENV] = journal
    _hub_witness.install(report=False)
    return journal


_WITNESS_FILE = _wire_hub_witness()
_WITNESS_DIR = os.path.dirname(_WITNESS_FILE)

from coordinator_core.session_hub_path import HUB_NAME as _HUB_NAME
from coordinator_core.session_hub_path import hub_for_common as _hub_for_common

_LIVE_HUB = str(
    _hub_for_common(Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))) / ".git")
)


def _witnessed_hub_entries(directory: "str | None" = None) -> "set[str]":
    """Entry names any journal of this run names, passed through `os.path.normcase`."""
    directory = directory or _WITNESS_DIR
    try:
        files = os.listdir(directory)
    except OSError:
        return set()
    return {
        os.path.normcase(record["entry"])
        for name in files
        for record in _hub_witness.read_journal(os.path.join(directory, name))
        if "entry" in record
    }


def _looks_like_a_harness_session_id(name: str) -> bool:
    try:
        return str(_uuid.UUID(name)) == name.lower()
    except (ValueError, AttributeError, TypeError):
        return False


def _live_hub_session_dirs(hub: "str | None" = None) -> set:
    with os.scandir(hub or _LIVE_HUB) as entries:
        return {e.name for e in entries if e.is_dir()}


def _named_by_a_foreign_live_process(name: str) -> bool:
    """`True` when `name` is a guard's `<host>-<pid>` fallback id and that pid is alive
    outside this test process and its children. A dead or own pid proves nothing."""
    from coordinator_core import host_facts

    host, _, pid = name.rpartition("-")
    if not pid.isdigit() or host.casefold() != host_facts.node().casefold():
        return False
    try:
        import psutil

        creator = psutil.Process(int(pid))
        return os.getpid() not in {creator.pid, *(p.pid for p in creator.parents())}
    except Exception:
        return False


def _dir_is_ours(name: str, hub: str, journal: str, window_start: int) -> "str | None":
    """Why the new hub entry `name` is this test's, or `None` when it is a peer's.

    `journal` is this process's witness file and `window_start` its size when the
    test began. A `meta.json` `stable_pid` differing from our `CLAUDE_PID` marks a
    peer only when the journal does not name the entry; so does a `<host>-<pid>` name
    whose live process is not ours. A verdict from an unseen
    child is journalled, so the run-level guard agrees with it."""
    folded = os.path.normcase(name)
    for record in _hub_witness.read_journal(journal):
        if os.path.normcase(record.get("entry", "")) == folded:
            return f"written by {record.get('test') or 'this test process or a child of it'}"
    if _named_by_a_foreign_live_process(name):
        return None
    ours = os.environ.get("CLAUDE_PID")
    if ours:
        try:
            with open(os.path.join(hub, name, "meta.json"), "r", encoding="utf-8") as fh:
                stamped = json.load(fh).get("stable_pid")
        except (OSError, ValueError, AttributeError):
            stamped = None
        if stamped and str(stamped) != str(ours):
            return None
    command = _hub_witness.unseen_child(_hub_witness.read_journal(journal, window_start))
    if command is None:
        return None
    _hub_witness.note_entry(journal, name, _hub_witness.current_test())
    return f"cannot rule out the unwitnessed child: {command}"


_LIVE_LESSONS_DIR = Path(__file__).resolve().parent.parent / "state" / "lessons"

_OWN_LIVE_STATE_DIRS = (
    Path(__file__).resolve().parent.parent / "state" / "improvement-queue",
    Path(__file__).resolve().parent.parent / "state" / "lessons-outbox",
    _LIVE_LESSONS_DIR,
)

# Read at import, before any test can re-point the session variables.
_OWN_SESSION_IDS = frozenset(
    value
    for var in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID")
    if (value := (os.environ.get(var) or "").strip())
)


def _lesson_is_a_peers(path: Path) -> bool:
    """`True` only when the lesson's `system.created_by_session` is a harness
    session id that differs from this process's own and has a directory in the
    live session hub. Unreadable, stampless, an id no session minted, or an
    unknown own session all return `False` (flag it)."""
    if not _OWN_SESSION_IDS:
        return False
    try:
        import yaml  # noqa: PLC0415

        stamped = yaml.safe_load(path.read_text(encoding="utf-8"))["system"]["created_by_session"]
    except Exception:
        return False
    return (
        isinstance(stamped, str)
        and _looks_like_a_harness_session_id(stamped)
        and stamped not in _OWN_SESSION_IDS
        and os.path.isdir(os.path.join(_LIVE_HUB, stamped))
    )


def _resolve_live_doe_lessons_outbox():
    root = (os.environ.get("REPO_CONTENT_ROOT") or "").strip()
    if not root:
        # Load coordinator_registry BY LOCATION, and do not leave
        # `coordinator/bin/lib` on `sys.path`. An earlier version inserted it at
        # position 0 and left it there: this runs at conftest IMPORT time, before
        # every test module in the repo is imported, so that directory would
        # shadow same-named modules for the whole session — the exact
        # import-precedence hazard this repo's root conftest exists to close,
        # reintroduced by a guard. The path entry is removed in a `finally`.
        try:
            import importlib.util as _ilu  # noqa: PLC0415
            import sys as _sys  # noqa: PLC0415

            _lib = Path(__file__).resolve().parent.parent / "coordinator" / "bin" / "lib"
            _added = str(_lib) not in _sys.path
            if _added:
                _sys.path.insert(0, str(_lib))
            try:
                _spec = _ilu.spec_from_file_location(
                    "_guard_coordinator_registry", str(_lib / "coordinator_registry.py")
                )
                _mod = _ilu.module_from_spec(_spec)
                _spec.loader.exec_module(_mod)
                root = _mod.content_root()
            finally:
                if _added:
                    try:
                        _sys.path.remove(str(_lib))
                    except ValueError:
                        pass
        except Exception:
            root = ""
    return (Path(root) / "state" / "lessons-outbox") if root else None


_LIVE_DOE_LESSONS_OUTBOX = _resolve_live_doe_lessons_outbox()


@_pytest.fixture(autouse=True)
def _no_live_state_corpus_writes(request: pytest.FixtureRequest):
    doe = _LIVE_DOE_LESSONS_OUTBOX
    guarded = _OWN_LIVE_STATE_DIRS + ((doe,) if doe is not None else ())
    before = {}
    for d in guarded:
        try:
            before[d] = set(os.listdir(d)) if d.is_dir() else set()
        except OSError:
            before[d] = set()
    yield
    for d in guarded:
        try:
            after = set(os.listdir(d)) if d.is_dir() else set()
        except OSError:
            continue
        gained = after - before[d]
        if d == _LIVE_LESSONS_DIR:
            gained = {name for name in gained if not _lesson_is_a_peers(d / name)}
        if gained:
            _pytest.fail(
                f"_no_live_state_corpus_writes: {d} gained {sorted(gained)!r} during "
                f"{request.node.nodeid} -- a write-root rung was not neutralized. "
                f"Set the seam's isolation root (QUEUE_APPEND_OUTPUT_ROOT / "
                f"LESSON_PROMOTE_OUTBOX_ROOT, dir must EXIST), strip "
                f"REPO_CONTENT_ROOT / AGENT_KLABAUTER_ROOT, and run the child cold -- a "
                f"warm-served CLI never receives any of them.",
                pytrace=False,
            )


@_pytest.fixture(autouse=True)
def _redirect_live_session_hub(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory):
    """Any `session.core.sessions_dir` resolution that lands on the REAL repo's hub
    is answered with a per-test tmp hub instead, so a cwd-derived root cannot mint
    or append live entries whatever session id the test carries. A test marked
    `real_home` is a read-only oracle against the live tree and keeps the real hub.

    Negative-spec: covers in-process `sessions_dir()` consumers only; code that
    composes `<root>/.coordinator-local/coordinator-sessions` itself, and child processes,
    still reach the live hub and stay with `_no_new_live_session_hub_entries`."""
    if request.node.get_closest_marker("real_home"):
        yield
        return

    from coordinator_core.session import core as _core

    original = _core._sessions_dir_resolve
    live = os.path.normcase(os.path.abspath(_LIVE_HUB))
    holder: dict = {}

    def _resolve(cwd):
        result = original(cwd)
        if result and os.path.normcase(os.path.abspath(result)) == live:
            if "hub" not in holder:
                holder["hub"] = str(
                    tmp_path_factory.mktemp("redirected-live-hub") / _HUB_NAME
                )
            return holder["hub"]
        return result

    _core.reset_sessions_dir_cache()
    monkeypatch.setattr(_core, "_sessions_dir_resolve", _resolve)
    yield
    _core.reset_sessions_dir_cache()


@_pytest.fixture(autouse=True)
def _op_latency_never_appends_to_live_hub(monkeypatch: pytest.MonkeyPatch):
    """Drop op-latency rows whose sink is the REAL hub's `logs/op-latency.jsonl`.

    `op_latency._write_entry` falls back to `Path.cwd()` when no repo is stamped, and a
    test's cwd is the live repo, so every in-process dispatch minted a row there and
    tripped `_no_writes_into_live_hub_entries` at teardown. Tests that assert rows give
    the writer a tmp repo, whose sink this guard leaves alone."""
    from coordinator_core.telemetry import op_latency as _op_latency

    original = _op_latency._append_line
    live_hub = os.path.normcase(os.path.abspath(_LIVE_HUB)) + os.sep

    def _guarded(sink, encoded):
        if os.path.normcase(os.path.abspath(sink)).startswith(live_hub):
            return
        return original(sink, encoded)

    monkeypatch.setattr(_op_latency, "_append_line", _guarded)
    yield


@_pytest.fixture(autouse=True)
def _redirect_live_hub_from_common_dir_resolver(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory):
    """Answer `claim_state._sessions_dir(<real repo .git>)` with a per-test tmp hub, and
    fail the test when it wrote anything there.

    `_redirect_live_session_hub` covers `session.core.sessions_dir`; this covers the
    explicit-common-dir resolver (`reap`, `fleet._common`, `record_pickup` re-export it),
    which a test handing it the live repo's `.git` would otherwise mint residue
    (`s1`, `probe-*`, `sess-*`) into. Patches every already-imported namespace holding
    the original function, not just its home module. `real_home` oracles keep the real hub."""
    if request.node.get_closest_marker("real_home"):
        yield
        return

    from coordinator_core import claim_state

    original = claim_state._sessions_dir
    live = os.path.normcase(os.path.abspath(_LIVE_HUB))
    holder: dict = {}

    def _resolve(common_dir):
        result = original(common_dir)
        if os.path.normcase(os.path.abspath(result)) == live:
            if "hub" not in holder:
                holder["hub"] = (
                    tmp_path_factory.mktemp("redirected-common-dir-hub") / _HUB_NAME
                )
            return holder["hub"]
        return result

    patched = []
    for mod_name, mod in list(sys.modules.items()):
        if mod_name.startswith("coordinator_core") and getattr(mod, "_sessions_dir", None) is original:
            mod._sessions_dir = _resolve
            patched.append(mod)
    try:
        yield
    finally:
        for mod in patched:
            mod._sessions_dir = original
    hub = holder.get("hub")
    if hub is not None and hub.is_dir():
        entries = sorted(p.name for p in hub.iterdir())
        _pytest.fail(
            f"test wrote {entries!r} under the REAL session hub {_LIVE_HUB} via the "
            "common-dir resolver. Point the code under test at a tmp_path repo.",
            pytrace=False,
        )


_HUB_WRITE_EVENTS = ("os.remove", "os.rename", "os.link", "os.symlink", "shutil.copyfile")
_hub_watch_active = False
_hub_written: "set[str]" = set()


def _hub_entry_of(target, hub: str) -> "str | None":
    """The top-level hub entry name `target` sits under, or `None` when it is outside `hub`,
    is the hub itself, or sits under a UUID-named (peer-session) entry."""
    if not isinstance(target, (str, bytes, os.PathLike)):
        return None
    try:
        path = os.path.normcase(os.path.abspath(os.fsdecode(target)))
    except (TypeError, ValueError):
        return None
    prefix = os.path.normcase(os.path.abspath(hub)) + os.sep
    if not path.startswith(prefix):
        return None
    name = path[len(prefix):].split(os.sep, 1)[0]
    if not name or _looks_like_a_harness_session_id(name):
        return None
    return name


def _hub_audit_hook(event: str, args: tuple) -> None:
    if not _hub_watch_active:
        return
    if event == "open":
        if len(args) >= 3 and isinstance(args[2], int) and args[2] & _WRITE_FLAGS:
            target = args[0]
        else:
            return
    elif event in _HUB_WRITE_EVENTS:
        target = args[1] if event != "os.remove" and len(args) > 1 else args[0]
    else:
        return
    if not isinstance(target, (str, bytes, os.PathLike)):
        return
    text = os.fsdecode(target)
    if _HUB_NAME in text:
        _hub_written.add(text)


sys.addaudithook(_hub_audit_hook)


def _writes_into_hub_entries(written, hub: str) -> "list[str]":
    """Sorted hub-relative paths in `written` that sit under a non-UUID hub entry."""
    prefix = os.path.normcase(os.path.abspath(hub)) + os.sep
    return sorted(
        {
            os.path.normcase(os.path.abspath(p))[len(prefix):]
            for p in written
            if _hub_entry_of(p, hub) is not None
        }
    )


_hub_entry_writers: "dict[str, str]" = {}


def _record_hub_entry_writers(leaked: "list[str]", nodeid: str) -> None:
    """Remember the first test that wrote each top-level hub entry in `leaked`."""
    for rel in leaked:
        _hub_entry_writers.setdefault(rel.split(os.sep, 1)[0], nodeid)


def _writers_of(names: "list[str]") -> str:
    """`name <- nodeid` pairs for the entries whose writing test was captured."""
    known = [f"{n} <- {_hub_entry_writers[n]}" for n in names if n in _hub_entry_writers]
    return "; ".join(known) if known else "writer not captured (child process?)"


@_pytest.fixture(autouse=True)
def _no_writes_into_live_hub_entries(request: pytest.FixtureRequest):
    """Fail a test whose own process wrote into a non-UUID entry of the real hub.

    Attribution is by audit hook, not by before/after stat: peers write the hub's
    shared infrastructure entries continuously, so a stat delta cannot tell their
    writes from this test's. Writes from a spawned child are not seen. The writing
    test is kept in `_hub_entry_writers` for the session-scoped append guard."""
    global _hub_watch_active
    hub = _LIVE_HUB
    _hub_written.clear()
    _hub_watch_active = True
    try:
        yield
    finally:
        _hub_watch_active = False
    leaked = _writes_into_hub_entries(list(_hub_written), hub)
    _hub_written.clear()
    _record_hub_entry_writers(leaked, request.node.nodeid)
    assert not leaked, (
        f"test wrote into existing entries of the REAL session hub {hub}: "
        f"{leaked!r} — the code under test resolved the hub from the process cwd "
        "while taking its session id from a fixture. Point it at a tmp_path repo."
    )


@_pytest.fixture(autouse=True)
def _no_new_live_session_hub_entries():
    hub = _LIVE_HUB
    try:
        before = _live_hub_session_dirs(hub)
    except OSError:
        yield
        return
    journal = os.environ.get(_hub_witness.FILE_ENV) or _WITNESS_FILE
    window_start = _hub_witness.journal_size(journal)
    yield
    try:
        after = _live_hub_session_dirs(hub)
    except OSError:
        return
    new_entries = after - before
    if not new_entries:
        return
    try:
        from coordinator_core.session import harness_registry

        live = set(harness_registry.snapshot())
    except Exception:
        live = set()
    leaked: "dict[str, str]" = {}
    for name in sorted(new_entries):
        if name in live or _looks_like_a_harness_session_id(name):
            continue
        why = _dir_is_ours(name, hub, journal, window_start)
        if why:
            leaked[name] = why
    assert not leaked, (
        "test created entries in the REAL repo's session hub "
        f"{hub}: {list(leaked)!r} ({'; '.join(f'{n}: {w}' for n, w in leaked.items())}) "
        "— a guard or CLI under test resolved its "
        "repo root from the process cwd (the live repo) while taking its "
        "session id from a fixture. Point the code under test at a tmp_path "
        "repo, or pass the root explicitly. See this file's Live session-hub "
        "litter guard note."
    )


# Per-session records the live pre-tool hooks write for any Bash call, including this
# run's own; a dir holding only these is a hook's session, never fixture litter.
_HOOK_OWNED_HUB_FILES = frozenset({"xs-lane.json", "em-prefire.json", "em-turns.json"})


def _preexisting_hub_litter_mtimes(hub: str) -> "dict[str, int]":
    """Newest mtime (ns) of each fixture-named dir in `hub`, over the dir itself and
    its direct files, keyed by dir name.

    "Fixture-named" is the complement of everything a live peer legitimately writes:
    UUID-shaped dirs (harness sessions), `liveness._NON_SESSION_DIR_NAMES` infra
    sinks, and names in the harness session registry. What remains is a handful of
    dirs, so the per-file stat never scales with the ~380-entry hub."""
    from coordinator_core.session import liveness

    try:
        with os.scandir(hub) as entries:
            names = [
                e.name
                for e in entries
                if e.is_dir()
                and e.name not in liveness._NON_SESSION_DIR_NAMES
                and not _looks_like_a_harness_session_id(e.name)
            ]
    except OSError:
        return {}
    if not names:
        return {}
    try:
        from coordinator_core.session import harness_registry, host_session_registry

        # trap: this runs inside the first test's setup, under the real settings home, and a
        # snapshot persists its folder cache there unless the persist is held off.
        with _pytest.MonkeyPatch.context() as mp:
            mp.setattr(host_session_registry, "_persist_folder_state", lambda folder, state: None)
            registered = set(harness_registry.snapshot())
    except Exception:
        registered = set()
    result: "dict[str, int]" = {}
    for name in names:
        if name in registered:
            continue
        path = os.path.join(hub, name)
        try:
            newest = os.stat(path).st_mtime_ns
            with os.scandir(path) as children:
                kids = list(children)
            if kids and all(c.name in _HOOK_OWNED_HUB_FILES for c in kids):
                continue
            for child in kids:
                newest = max(newest, child.stat().st_mtime_ns)
        except OSError:
            continue
        result[name] = newest
    return result


def _appended_hub_litter(before: "dict[str, int]", after: "dict[str, int]") -> "list[str]":
    """Sorted names present in `before` whose newest mtime moved in `after`."""
    return sorted(n for n, m in before.items() if n in after and after[n] != m)


@contextlib.contextmanager
def _watch_preexisting_hub_litter(hub: str):
    """Fail on exit when a fixture-named dir that already sat in `hub` at entry was
    written into meanwhile -- the append half `_no_new_live_session_hub_entries`
    cannot see."""
    before = _preexisting_hub_litter_mtimes(hub)
    yield
    appended = _appended_hub_litter(before, _preexisting_hub_litter_mtimes(hub))
    if appended:
        _pytest.fail(
            f"_no_appends_into_preexisting_hub_litter: fixture-named dir(s) {appended!r} "
            f"in the REAL session hub {hub} were written into during this run "
            f"({_writers_of(appended)}) -- "
            "a test or child process resolved the hub from the process cwd while "
            "taking its session id from a fixture. Delete the dir and point the "
            "writer at a tmp_path repo.",
            pytrace=False,
        )


@_pytest.fixture(scope="session", autouse=True)
def _no_appends_into_preexisting_hub_litter():
    """Session-scoped by design: two listings per run instead of two per test.
    Per-test attribution is knowingly lost; the message names the dir and `-k`
    localizes."""
    with _watch_preexisting_hub_litter(_LIVE_HUB):
        yield


# ---------------------------------------------------------------------------
# Live cross-repo-inbox write guard — P128-C2,
# docs/plans/2026-09-12-stop-engine-memo-fixtures-reaching-a-liv.md
# ---------------------------------------------------------------------------
#
# Eighteen synthetic fixture memos landed in project-rag's REAL
# `state/cross-repo/inbox/` on 2026-09-04, because the memo fixtures set only
# `CLAUDE_HOME` while `COORDINATOR_SETTINGS_HOME` — consulted first by
# `_settings_home.settings_home()` — stayed pointed at the real machine-local
# registry until `0f0cd2b180` closed that vector two days later. Same
# eager-at-import-time discipline as `_resolve_live_doe_lessons_outbox`
# above and for the identical reason: resolving lazily inside a test risks a
# cold-env test running first and poisoning the ambient environment this
# reads, which would silently disarm the guard for the whole session. The
# root set is resolved here, before `_quarantine_real_home` (or any other
# fixture) applies, against the AMBIENT pre-quarantine environment.


def _resolve_live_inbox_roots() -> "tuple[str, ...]":
    own_repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    roots = [os.path.join(memo_corpus.memo_corpus_root(own_repo_root), "inbox")]
    try:
        from coordinator_core.ops.fleet import _memo_resolver  # noqa: PLC0415

        registered_repos = _memo_resolver.read_registry_repos()
    except Exception:
        registered_repos = {}
    for repo_path in registered_repos.values():
        try:
            corpus_root, _ = memo_corpus.receiver_inbox_root(repo_path)
        except Exception:
            continue
        roots.append(os.path.join(corpus_root, "inbox"))
    return tuple(roots)


_LIVE_INBOX_ROOTS = _resolve_live_inbox_roots()


def _live_inbox_roots() -> "tuple[str, ...]":
    return _LIVE_INBOX_ROOTS


_inbox_watch_roots: "tuple[str, ...]" = ()
_inbox_written: "set[str]" = set()


def _record_inbox_write(target) -> None:
    if not _inbox_watch_roots or not isinstance(target, (str, bytes, os.PathLike)):
        return
    try:
        path = os.path.abspath(os.fsdecode(target))
    except (TypeError, ValueError):
        return
    for root in _inbox_watch_roots:
        if path.startswith(root + os.sep):
            _inbox_written.add(path)
            return


_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT


def _inbox_audit_hook(event: str, args: tuple) -> None:
    # In-process writes only: a subprocess's writes are never attributed.
    if event == "open":
        if len(args) >= 3 and isinstance(args[2], int) and args[2] & _WRITE_FLAGS:
            _record_inbox_write(args[0])
    elif event in ("os.rename", "os.link", "os.symlink"):
        _record_inbox_write(args[1])
    elif event == "shutil.copyfile":
        _record_inbox_write(args[1])


sys.addaudithook(_inbox_audit_hook)


@_pytest.fixture(autouse=True)
def _no_live_inbox_writes_from_suite():
    """Fail when THIS process wrote into a live inbox during the test.

    A directory delta alone is not enough: peer sessions deliver memos to the
    same inboxes at any moment. A new file counts only if the audit hook saw
    this process open/rename/link it.
    """
    global _inbox_watch_roots
    roots = tuple(os.path.abspath(r) for r in _live_inbox_roots())
    before = {}
    for root in roots:
        try:
            with os.scandir(root) as entries:
                before[root] = {e.name for e in entries}
        except OSError:
            before[root] = set()
    _inbox_written.clear()
    _inbox_watch_roots = roots
    try:
        yield
    finally:
        _inbox_watch_roots = ()
    for root in roots:
        try:
            with os.scandir(root) as entries:
                after = {e.name for e in entries}
        except OSError:
            continue
        leaked = sorted(
            n
            for n in after - before[root]
            if os.path.join(root, n) in _inbox_written
        )
        if leaked:
            _pytest.fail(
                f"_no_live_inbox_writes_from_suite: {root} gained {leaked!r} — a "
                "test delivered into a LIVE cross-repo inbox. Point the receiver "
                "at a tmp_path repo instead.",
                pytrace=False,
            )


# ---------------------------------------------------------------------------
# Environment-answered mode defaults — suite-wide quarantine, same class as the
# real-home quarantine above.
#
# `MODE_KEYS` entries may declare an `environment_default` (see
# `coordinator_core.session.mode_resolution`). `compaction_warnings` does: it
# answers `informational` on a box that is not the developer's own. Correct behaviour, and it makes an AMBIENT MACHINE FACT load-bearing
# for every test asserting anything downstream of that key.
#
# Left unpinned, such a test passes on an attended box and fails in a cloud
# session while naming neither — the same shape as the `HOME` leak this file
# was written for, and just as invisible. Measured 2026-09-05: eleven
# `coordinator_core/hooks` tests, none of which mentioned locality.
#
# Pinned to ABSTAIN, so the static default governs and tests reproduce
# attended-box behaviour by default. A test exercising the environment leg
# re-patches this itself and says so in its own name.
#
# SCOPE LIMIT, LOAD-BEARING: a `monkeypatch` does not cross a process
# boundary. A test that spawns the real hook (see
# `coordinator_core/tests/test_fleet_mode_process_boundary.py`) is NOT covered
# here and must state the value it wants in the subprocess's own inputs —
# never rely on "no fleet file" meaning `standard`.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Guard level — suite-wide pin to `strict`.
#
# The product default follows the machine profile (machine_profile.guard_level:
# strict on an author box, warn on a consumer box), so an unpinned test would
# read the ambient registry and see a deny or an `allow` advisory depending on
# the box. Tests that assert a guard's deny envelope state the level instead.
# The per-package conftests (bash_guards, hooks, write_guards) pin the same
# value; this covers every other test directory. A test exercising the warn or
# off leg sets MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL itself.
#
# SCOPE LIMIT: a `monkeypatch` does not cross a process boundary that builds
# its own env; a test spawning a real hook states the level in the child's env.
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_real_time_machine_exclusion(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import temp_layout

    monkeypatch.setattr(temp_layout, "_exclude_from_time_machine", lambda folder: None)


@pytest.fixture(autouse=True)
def _pin_guard_level_strict_suite_wide(monkeypatch: pytest.MonkeyPatch):
    from coordinator_core import machine_profile

    monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL", "strict")
    machine_profile.reset_cache()
    yield
    machine_profile.reset_cache()


@pytest.fixture(autouse=True)
def _isolate_engine_first_once_sentinel_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Point the once-per-session sentinel root at a per-test dir so constant session ids never
    see a sentinel left by an earlier test or an earlier pytest run."""
    from coordinator_core.hooks import _engine_first_once

    root = tmp_path / "engine-first-once"
    monkeypatch.setattr(_engine_first_once, "_sentinel_root", lambda: str(root))
    yield


@pytest.fixture(autouse=True)
def _pin_out_of_repo_write_block_off_suite_wide(monkeypatch: pytest.MonkeyPatch):
    from coordinator_core import machine_profile

    monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_FEATURE_OUT_OF_REPO_WRITE_BLOCK", "off")
    machine_profile.reset_cache()
    yield
    machine_profile.reset_cache()


@pytest.fixture(autouse=True)
def _pin_environment_answered_mode_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        monkeypatch.setattr(
            "coordinator_core.session.mode_resolution."
            "_compaction_default_for_environment",
            lambda env=None: None,
        )
    except (ImportError, AttributeError):  # pragma: no cover - import-order safety
        pass


# ---------------------------------------------------------------------------
# Auto-compact window — suite-wide quarantine, same class as the two above.
#
# `CLAUDE_CODE_AUTO_COMPACT_WINDOW` sets the window Claude Code compacts
# against, and the context-pressure bands are runway distances back from
# `window - 33,000`. An operator who sets it fleet-wide (this PM does, to
# 500,000) therefore moves every band in every test that asserts anything
# downstream of a reading — a fixture chosen against a 1,000,000-token window
# lands in a different band, and the test names neither the window nor the
# variable it moved with.
#
# Pinned to ABSENT, so the model window governs and tests reproduce
# unoverridden behaviour by default. A test exercising the override leg sets
# it itself and says so in its own name — see
# `coordinator_core/hooks/tests/test_postuse_context_pressure.py ::
# test_threshold_matches_the_established_cloud_cut_under_the_env_override`.
#
# SCOPE LIMIT, same as above: a `monkeypatch` does not cross a process
# boundary. A test that spawns the real hook must state the window it wants in
# the subprocess's own environment.
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _pin_repo_hosts_coordinator_state(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fixture repos read as onboarded unless the test carries `@pytest.mark.foreign_repo`."""
    if request.node.get_closest_marker("foreign_repo") is not None:
        return
    from coordinator_core.ops.dispatch_emit import process_artifact_policy

    monkeypatch.setattr(process_artifact_policy, "hosts_coordinator_state", lambda root: True)


@pytest.fixture(autouse=True)
def _pin_auto_compact_window_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", raising=False)


# ---------------------------------------------------------------------------
# Foreign-process kill tripwire
# ---------------------------------------------------------------------------
#
# The suite runs on a box carrying dozens of live sessions; it must be unable
# to signal any process it did not spawn. Installed at import, so it covers
# every xdist worker. A test's own monkeypatch of `os.kill` still wins (it
# replaces this wrapper for that test only), which is fine: a patched kill
# reaches nothing.
#
# Traps: on Windows `os.kill(pid, 0)` is NOT a liveness probe -- signal 0 is
# CTRL_C_EVENT, sent via GenerateConsoleCtrlEvent to every process in the
# group, and pid 0 means the whole console, i.e. the session hosting pytest.
# Only Python-level kills are caught; a raw ctypes TerminateProcess or a
# `-c` child that never imports this conftest is outside the wrapper's reach.


class ForeignProcessKill(RuntimeError):
    pass


def _is_own_process_tree(pid: int) -> bool:
    from coordinator_core.testing import orphan_reaper

    me = os.getpid()
    if pid == me or pid in orphan_reaper.ending:
        return True
    try:
        import psutil
    except ImportError:
        return False
    try:
        return any(p.pid == me for p in psutil.Process(pid).parents())
    except psutil.NoSuchProcess:
        return True
    except psutil.Error:
        return False


def _refuse_foreign(pid, what: str) -> None:
    if not isinstance(pid, int) or pid <= 0 or not _is_own_process_tree(pid):
        raise ForeignProcessKill(
            f"{what} targeted pid {pid!r}, outside this test process's tree -- "
            "a test may only signal processes it spawned."
        )


_real_os_kill = os.kill


def _guarded_os_kill(pid, sig):
    # On POSIX, signal 0 to one pid delivers nothing: it is a liveness probe (fs_containment's dead-run
    # sweep probes every basetemp owner), and refusing it aborted every pytest start while any peer's
    # pytest was live. Trap: on Windows signal 0 is CTRL_C_EVENT, and pid <= 0 reaches a whole group.
    if not (sig == 0 and sys.platform != "win32" and isinstance(pid, int) and pid > 0):
        _refuse_foreign(pid, f"os.kill(sig={sig!r})")
    return _real_os_kill(pid, sig)


os.kill = _guarded_os_kill

try:
    import psutil as _psutil_for_tripwire
except ImportError:
    _psutil_for_tripwire = None

if _psutil_for_tripwire is not None:
    def _wrap_psutil(name) -> None:
        real = getattr(_psutil_for_tripwire.Process, name)

        def guarded(self, *args, **kwargs):
            _refuse_foreign(self.pid, f"psutil.Process.{name}")
            return real(self, *args, **kwargs)

        setattr(_psutil_for_tripwire.Process, name, guarded)

    for _name in ("kill", "terminate", "send_signal", "suspend"):
        _wrap_psutil(_name)


# dispatch_emit/tests isolation. Fixtures declared in a Package-level conftest bind to the first
# Package node pytest builds for that dir; an argument order that revisits the dir after an
# unrelated file builds a second node, and the conftest's fixtures stop matching it. Declared
# here they bind to no Package node, so they attach in any argument order.
_DISPATCH_EMIT_TESTS = Path(__file__).resolve().parent / "ops" / "dispatch_emit" / "tests"


def _under_dispatch_emit_tests(request) -> bool:
    return _DISPATCH_EMIT_TESTS in Path(str(request.node.path)).resolve().parents


@pytest.fixture(autouse=True)
def _no_ambient_plugin_root(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fixture rosters name agent types no real plugin ships; an ambient CLAUDE_PLUGIN_ROOT would
    arm emit-time agent-type resolution against them. A degraded host refuses every surviving
    coordinator: agentType, so the default host is the plugin-resolving one; degradation tests
    set COORDINATOR_AGENT_TYPE_HOST."""
    if not _under_dispatch_emit_tests(request):
        return
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")


@pytest.fixture(autouse=True)
def _worker_home_plugin_root_unresolvable(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep worker-launch tests off the box's live plugin checkout; they exercise the real non-refusing degradation."""
    if request.node.path.name == "test_codex_home_isolation.py":
        return
    from coordinator_core.codex_runner import codex_spawn_env

    for name in ("registry_get", "resolve_content_root_spawn_free", "installed_cache_plugin_root", "installed_plugin_root"):
        if hasattr(codex_spawn_env, name):
            monkeypatch.setattr(codex_spawn_env, name, lambda *a, **kw: None)


# An unhoisted, unstaged script is a shape production never emits; only these literal-text modules lift the
# runner cap, never dispatch_emit-wide (emit.py and ask_roadmap.py share it, and cap tests expect the refusal).
_LITERAL_TEXT_MODULES = frozenset({
    "test_resume_script_without_token.py",
    "test_ask_compose.py", "test_ask_compose_end_to_end.py", "test_ask_compose_prompt_fragments.py", "test_ask_compose_anchor_premises.py",
    "test_ask_compose_bound_sizing_path.py", "test_ledger_clause_narrowing_keeps_tree.py",
    "test_ask_compose_empty_diff_incomplete_prep_closes_spawns.py", "test_ask_compose_already_at_head_no_sha_closes.py",
    "test_ask_compose_already_at_head_no_sha_closes_spawns.py", "test_ask_compose_already_delivered_closes_landed.py",
    "test_ask_compose_already_delivered_closes_landed_spawns.py", "test_ask_compose_cross_repo_footprint_route.py",
    "test_ask_compose_run_end_validation.py", "test_ask_compose_gate_in_process.py", "test_ask_gate.py",
    "test_ask_compose_xs_fast_path.py", "test_ask_compose_ledger_recovery_loop.py", "test_ask_compose_m_spine_direct.py",
    "test_ask_compose_pin_drift_halt.py", "test_ask_compose_scout_transcript_unreadable.py",
    "test_ask_compose_sizing_assemble_failed_detail.py", "test_ask_compose_engine_assemble.py",
    "test_ask_bundle_split_e2e.py", "test_reply_sidecar.py",
    "test_refire_replans_register_and_token.py", "test_revise_row_replans_in_run_any_arm.py",
    "test_ask_compose_size_then_plan.py", "test_ask_compose_research_belts.py",
    "test_ask_compose_objective_legs.py", "test_ask_compose_review_reverify.py",
    "test_ask_compose_commit_command_inline.py",
    "test_agent_leg_remote.py", "test_ask_checkpoint_carries_sizing.py",
    "test_ask_checkpoint_waits_for_wave_tests.py", "test_ask_halt_detail.py",
    "test_ask_halt_names_criterion_blocking_drops.py", "test_ask_last_wave_no_checkpoint.py",
    "test_ask_owed_handback.py", "test_ask_plan_prep_repair_prompt_complete.py",
    "test_ask_refusal_owed_next_action.py", "test_ask_roadmap.py", "test_brief_outranks_relayed_chat.py",
    "test_chain_hop_consumes_written_sizing.py", "test_close_job_next_action_run_id.py",
    "test_criterion_leg_judge_gating.py", "test_executor_error_halts_naming_row.py",
    "test_family_cli_failure_halt.py", "test_halt_exit_terminal_stage.py", "test_halt_names_one_refire.py",
    "test_judge_deferred_fields_and_verbatim_refusal.py", "test_late_row_dispatch_same_gates.py",
    "test_ledger_check_empty_register_is_refusal.py", "test_ledger_em_context_row_never_halts.py",
    "test_ledger_halt_names_only_register_rows.py", "test_ledger_owed_by_rows_land_code.py",
    "test_ledger_remaining_prompt_footprint.py", "test_ledger_replan_retires_superseded.py",
    "test_ledger_sandbox_discharge_never_halts.py", "test_leg_reads_recorded_ask_not_live_pm_turn.py",
    "test_m_plus_chain_child_no_nested_reader.py", "test_next_action_valid_revise_input.py",
    "test_no_redundant_verify_leg.py", "test_pipeline_compose_close_criterion_not_met.py",
    "test_pipeline_compose_halts_unless_fail_closed.py", "test_plan_route_empty_register_ledger_check.py",
    "test_pm_row_remedy.py", "test_refire_plans_revise_rows_compose.py",
    "test_refire_post_approval_halt_resumes_approved_plan.py", "test_refire_remeasures_stale_test_leg.py",
    "test_research_route_chains_in_run.py", "test_research_split_chains_in_run.py",
    "test_resume_ledger_carries_gap_lines.py", "test_resume_ledger_unclaimed_rows_no_blocking.py",
    "test_reverify_no_assertion_text_infra.py", "test_review_out_of_footprint_demand_advisory.py",
    "test_row_verify_folds_into_terminal.py", "test_stage_hijack_tripwire_compose.py",
    "test_staged_resume_after_guard_denial.py", "test_structured_reply_parse_recovery.py",
    "test_ue_phase_dispatch_types.py", "test_xs_scout_values.py",
    "test_refire_replans_unclaimed_rows_of_open_plan.py",
    "test_refire_withheld_plus_unclaimed_replans_and_executes_spawns.py",
    "test_refire_zero_dispatchable_already_landed_incident.py",
    "test_stop_rule_halt_writes_halted_record.py",
    "test_resume_cached_gate_legacy_stage_reply.py",
    "test_reported_plan_path_is_located.py",
    "test_resume_script_without_token.py",
    "test_resume_script_names_no_unsupplied_export.py",
    "test_skipped_commit_halt_writes_marker.py",
    "test_size_then_plan_e2e.py",
    "test_vitest_cap_and_row_local_block.py",
    "test_ask_fold_reads_disk_manifest_e2e.py",
    "test_ask_intake_sizing_submission.py",
    "test_ask_research_classification.py",
    "test_ask_scout_design_route.py",
    "test_ask_sizing_refire_composes_no_size_stage.py",
    "test_ask_test_legs_reuse_once_per_sha.py",
    "test_launcher_child_chain_carries_path.py",
    "test_launcher_child_m_plus_chains_incident.py",
    "test_launcher_child_staged_twin_incident.py",
    "test_xs_launcher_child_never_nests_incident.py", "test_xs_one_row_leg_budget.py",
    "test_xs_review_waiver.py",
    "test_ask_script_hoisted_bindings.py",
    "test_ask_m_first_stage.py",
    "test_belt_gate_native_in_process.py",
    "test_bg_isolation_refusal_e2e.py",
    "test_chain_hop_resize_never_hands_off_again.py",
    "test_chain_stage_resume_twin_run_id.py",
    "test_cli_ask_stop_after.py",
    "test_engine_owned_rows_judged_at_engine_root.py",
    "test_every_emitted_leg_names_its_sidecar.py",
    "test_family_cli_failure_halt.py",
    "test_fanout_exit_criterion.py",
    "test_gate_leg_carries_bash.py",
    "test_grok_402_ask_end_to_end.py",
    "test_missing_leg_return_named.py",
    "test_refire_after_ledger_halt_executes_unmet_rows_incident.py",
    "test_refire_after_ledger_halt_resumes_incident.py",
    "test_refire_already_staged_dispatches_executors_incident.py",
    "test_refire_landed_met_ledger_closes_in_run.py",
    "test_refire_ledger_halt_incident_falsifier.py",
    "test_refire_ledger_halt_replays_20261022.py",
    "test_refire_pivot_halt_replans_from_scratch.py",
    "test_refire_owns_predecessor_withheld_hunks.py",
    "test_halt_next_action_describe_contract.py", "test_chain_handoff_twin_run_id_round_trip.py", "test_ask_checkpoint_trailer_runtime.py",
    "test_ask_intake_slice_context.py", "test_ask_phase_child_args_and_failure.py", "test_ask_prompts_name_sidecar_dir.py",
    "test_brief_clauses_name_only_supplied_artifacts.py", "test_invoke_prompts_carry_reconcile_clause.py", "test_ue_rag_mandate_routes.py",
    "test_research_close_params_grounding.py", "test_plan_path_single_date.py", "test_reconcile_never_flips_pm_verbatim.py",
    "test_stop_rule_row_not_landed.py", "test_belt_gate_folded_into_engine_ops.py", "test_emit_research_belts.py",
    "test_every_emit_route_composes_review.py", "test_op_em_size_threading.py", "test_op_research_per_group.py",
    "test_research_stage_family_acceptance.py", "test_sizing_fire_routes.py", "test_stage_read_per_read_sidecar.py",
    "test_stop_after_survives_chained_runs_e2e.py", "test_widen_updates_row_commit_scope.py", "test_row_prompt_economy.py",
})


# These read a delivered script by its source spelling; delivery renames and minifies it, pinned by
# test_script_rename and test_script_minify.
_SOURCE_SPELLING_MODULES = frozenset({
    "test_resume_script_without_token.py",
    "test_ask_m_first_stage.py", "test_every_emit_route_composes_review.py", "test_emit_research_belts.py",
    "test_hold_rows.py", "test_ask_phase_child_args_and_failure.py", "test_small_ask_spend_cut.py",
    "test_cli_ask_stop_after.py", "test_ask_baton_input_spawns.py",
})


_CAP_PINNING_NAME = re.compile(r"size|cap|ceiling|budget|overflow|twin|bytes")


def _reads_literal_ask_text(name: str) -> bool:
    """A listed literal-text module, or a composer one (`test_ask_compose_*`, `test_ask_stage_*`) that does not itself pin a size or cap."""
    return name in _LITERAL_TEXT_MODULES or (
        name.startswith(("test_ask_compose_", "test_ask_stage_")) and not _CAP_PINNING_NAME.search(name))


@pytest.fixture(autouse=True, scope="module")
def _literal_ask_text_caps_for_module_fixtures(request: pytest.FixtureRequest):
    """A module-scoped fixture that composes the script runs before any function-scoped patch, so the cap lift is also applied per module."""
    if not (_under_dispatch_emit_tests(request) and _reads_literal_ask_text(request.node.path.name)):
        yield
        return
    from coordinator_core.ops.dispatch_emit import ask_compose, emit

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
        mp.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)
        yield


@pytest.fixture(autouse=True)
def _unhoisted_ask_scripts(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Composer tests assert on literal script text; hoisting is pinned by test_ask_compose_prompt_fragments."""
    if not _under_dispatch_emit_tests(request):
        return
    from coordinator_core.ops.dispatch_emit import prompt_fragments

    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)
    if _reads_literal_ask_text(request.node.path.name):
        from coordinator_core.ops.dispatch_emit import emit

        monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
        from coordinator_core.ops.dispatch_emit import ask_compose

        monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)
        # these modules pin the sharing passes, or assert on text only the shared shape carries
        if request.node.path.name not in (
            "test_ask_compose_shared_body_blocks.py", "test_ask_compose_refire_code_dedup.py",
            "test_ask_compose_ue_engine_facts.py", "test_ask_compose_ledger_resume.py",
        ):
            for share in ("_share_body_blocks", "_share_arrow_clones"):
                monkeypatch.setattr(ask_compose, share, lambda script: script)


@pytest.fixture(autouse=True)
def _source_spelled_scripts(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the delivered script's identifiers and layout for the modules that read them."""
    if not (_under_dispatch_emit_tests(request) and request.node.path.name in _SOURCE_SPELLING_MODULES):
        return
    from coordinator_core.ops.dispatch_emit import ask_staged_prompts, script_minify, script_rename

    monkeypatch.setattr(ask_staged_prompts, "compact_delivered", lambda script: script)
    monkeypatch.setattr(script_rename, "shorten_identifiers", lambda script, *_a, **_k: script)
    monkeypatch.setattr(script_minify, "minify_code", lambda script, *_a, **_k: script)


@pytest.fixture(autouse=True)
def _no_ambient_box_terms(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """A box whose machine-local registry names box terms would preamble every CLI-driven brief
    here; tests that exercise the default patch it back in."""
    if not _under_dispatch_emit_tests(request):
        return
    from coordinator_core import machine_resolver
    from coordinator_core.bash_guards._heavy_admission_contract import KEY_VITEST_MAX_WORKERS
    from coordinator_core.ops.dispatch_emit.cli import BOX_TERMS_KEY

    real = machine_resolver.registry_get
    masked = {BOX_TERMS_KEY, KEY_VITEST_MAX_WORKERS}
    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key: None if key in masked else real(key)
    )


@pytest.fixture(autouse=True)
def _write_set_reads_clean(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI plan route refuses on a dirty or unreadable write set; fixture repos here are fake
    `.git` dirs, so the guard is stubbed. test_dirty_write_set* modules run the real function."""
    if not _under_dispatch_emit_tests(request):
        return
    if request.module.__name__.rpartition(".")[2].startswith("test_dirty_write_set"):
        return
    from coordinator_core.ops.dispatch_emit import dirty_write_set

    monkeypatch.setattr(dirty_write_set, "guard_against_dirty_write_set", lambda *a, **k: None)


# ---------------------------------------------------------------------------
# Real engine-records tripwire
# ---------------------------------------------------------------------------
#
# A pytest session must not add fixture run ids to the operator's REAL
# `machine-local/engine-records/*/coordinator-warp-live-run-index.json`.
# Fixture additions fail the session; other additions (live peers share these
# indexes) only warn. Skipped on xdist workers and when the real dir is absent.

import re as _re

# Trap: detection is by id shape. A fixture minting a new id shape only warns; extend this
# pattern with the new shape when a fixture is added.
_FIXTURE_RUN_ID_RE = _re.compile(
    r"^(?:ask-20261013T000000-abcdef|run[0-9]+|ask-2099.*|plan-20261104T.*|.*submit-budget-bench.*|ask-.*-(?:fresh|ghost)[0-9]+)$"
)
_LIVE_RUN_INDEX_FILE = "coordinator-warp-live-run-index.json"


def is_fixture_run_id(run_id: str) -> bool:
    """True for a run id only a test or benchmark fixture mints."""
    return bool(_FIXTURE_RUN_ID_RE.match(run_id))


def snapshot_engine_records(settings_home: str) -> dict[str, frozenset]:
    """`{key dir name: run-id set}` under `<settings_home>/machine-local/engine-records`; `{}` when absent."""
    root = Path(settings_home) / "machine-local" / "engine-records"
    try:
        names = os.listdir(root)
    except OSError:
        return {}
    snap: dict[str, frozenset] = {}
    for name in names:
        runs: frozenset = frozenset()
        try:
            data = json.loads((root / name / _LIVE_RUN_INDEX_FILE).read_text(encoding="utf-8"))
            runs = frozenset(data.get("runs") or {})
        except (OSError, ValueError, AttributeError):
            pass
        snap[name] = runs
    return snap


def diff_engine_records(before: dict[str, frozenset], after: dict[str, frozenset]):
    """`(added_dirs, fixture_additions, other_additions)`; removals are ignored.

    The addition lists hold `(dir, run_id)` pairs.
    """
    added_dirs = sorted(set(after) - set(before))
    fixture: list = []
    other: list = []
    for name, runs in sorted(after.items()):
        for run_id in sorted(runs - before.get(name, frozenset())):
            (fixture if is_fixture_run_id(run_id) else other).append((name, run_id))
    return added_dirs, fixture, other


_SESSION_TEMP_ATTR = "_managed_temp_session"
_CHOSEN_BASETEMP_ATTR = "_managed_temp_chosen_basetemp"


def default_basetemp_to_temp_layout(config) -> None:
    """Without --basetemp pytest uses <Temp>/pytest-of-<user>/pytest-current, a shared symlink
    that goes stale and locks; default it to a per-run temp_layout dir. A caller's value is kept.
    """
    if config.option.basetemp:
        return
    from coordinator_core import temp_layout

    root = temp_layout.pytest_basetemp_root(config.rootpath)
    root.mkdir(parents=True, exist_ok=True)
    if not hasattr(config, "workerinput"):
        fs_containment._sweep_dead_runs(root)
    chosen = str(root / ("%d-%s" % (os.getpid(), os.urandom(3).hex())))
    config.option.basetemp = chosen
    setattr(config, _CHOSEN_BASETEMP_ATTR, Path(chosen))
    config._agent_klabauter_default_basetemp = chosen
    # tmpdir's pytest_configure may already have built its factory from the empty option.
    factory = getattr(config, "_tmp_path_factory", None)
    if factory is not None and getattr(factory, "_given_basetemp", None) is None:
        factory._given_basetemp = Path(chosen)


_ROOT_BEFORE_ATTR = "_managed_temp_root_before"
MANAGED_TEMP_ROOT_LEFT_PREFIX = "managed-temp: left under coordinator root: "


def managed_temp_own_root_entries() -> set[Path]:
    """Own-pid entries in every pid-owned ``COORDINATOR_ROOT_WRITERS`` dir: listdir per writer dir, no walk."""
    from coordinator_core import temp_layout

    mine = f"{os.getpid()}-"
    found: set[Path] = set()
    for root in temp_layout.pytest_sweep_roots():
        try:
            owners = [p for p in root.iterdir() if p.is_dir()]
        except OSError:
            continue
        for owner_dir in owners:
            is_fleet = owner_dir.name == temp_layout.FLEET_DIRNAME
            scope = temp_layout.SCOPE_FLEET if is_fleet else temp_layout.SCOPE_REPO
            for writer in temp_layout.COORDINATOR_ROOT_WRITERS:
                if writer.scope != scope or writer.owner != temp_layout.OWNER_SIGNAL_PID:
                    continue
                try:
                    names = os.listdir(writer.directory(owner_dir))
                except OSError:
                    continue
                found.update(writer.directory(owner_dir) / n for n in names if n.startswith(mine))
    return found


def managed_temp_session_start(session: pytest.Session) -> None:
    """Point ``tempfile.tempdir`` at a managed per-process session dir (workers get their own)."""
    from coordinator_core import temp_layout

    # A run of `coordinator/` never loads this file as a conftest; the root conftest calls this.
    node_starts.register(session.config)
    if getattr(session.config, _SESSION_TEMP_ATTR, None) is not None:
        return
    setattr(session.config, _ROOT_BEFORE_ATTR, managed_temp_own_root_entries())
    default_basetemp_to_temp_layout(session.config)
    path = temp_layout.make_managed_temp_dir("pytest-session")
    setattr(session.config, _SESSION_TEMP_ATTR, (path, tempfile.tempdir))
    tempfile.tempdir = str(path)


MANAGED_TEMP_LEFT_BY_PREFIX = "managed-temp: left by "
MANAGED_TEMP_AFTER_LAST_TEST = " (after last test)"
_SESSION_TEMP_SEEN_ATTR = "_managed_temp_seen"


def managed_temp_note_test(session: pytest.Session, nodeid: str) -> None:
    """One ``os.listdir`` of the session dir after a test: each new top-level name is charged to ``nodeid``.

    Limit: the first test after which a name appears is blamed, so a legitimate mid-session
    ``coordinator`` skeleton (pruned at finish) blames its creator, not a later leaker. The tree is
    never walked.
    """
    state = getattr(session.config, _SESSION_TEMP_ATTR, None)
    if state is None:
        return
    seen = getattr(session.config, _SESSION_TEMP_SEEN_ATTR, None)
    if seen is None:
        seen = {"names": {}, "last": None}
        setattr(session.config, _SESSION_TEMP_SEEN_ATTR, seen)
    seen["last"] = nodeid
    try:
        names = os.listdir(state[0])
    except OSError:
        return
    for name in names:
        seen["names"].setdefault(name, nodeid)


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem):
    try:
        return (yield)
    finally:
        managed_temp_note_test(item.session, item.nodeid)
        before = _ENVIRON_BEFORE.pop(item.nodeid, None)
        if before is not None:
            _fail_on_environ_leak(item, before)


def _managed_temp_left_by(seen: "dict | None", name: str) -> str:
    """``<nodeid>`` for a name seen after a test; ``<file> (after last test)`` for one that appeared later."""
    seen = seen or {"names": {}, "last": None}
    nodeid = seen["names"].get(name)
    if nodeid is not None:
        return nodeid
    last = seen["last"]
    return (last.split("::", 1)[0] if last else "<no test>") + MANAGED_TEMP_AFTER_LAST_TEST


def _reap_default_basetemp(session: pytest.Session, exitstatus) -> None:
    """Remove a basetemp this module minted, on exit 0/5. A leftover is renamed into ``.reap``."""
    chosen = getattr(session.config, "_agent_klabauter_default_basetemp", None)
    if not chosen or int(exitstatus) not in (0, 5):
        return
    fs_containment.remove_or_tombstone(Path(chosen))


def managed_temp_session_finish(session: pytest.Session, exitstatus) -> None:
    """Restore ``tempfile.tempdir``; any entry left in the session dir fails a passing session.

    Empty dirs under ``coordinator/`` are the helper's own skeleton (a managed dir created while
    the session dir was the Temp root), pruned before the listing. A ``coordinator/*/clean-mirror`` holder is the
    overlay verify's persistent cache, and its ``overlay-run.identity.jsonl`` its log: neither is a leak, both are
    removed before the listing.
    """
    node_starts.finish(session)  # the host ends before the session Temp is listed
    _reap_default_basetemp(session, exitstatus)
    if not hasattr(session.config, "workerinput"):
        fs_containment.empty_parked()
    state = getattr(session.config, _SESSION_TEMP_ATTR, None)
    if state is None:
        return
    setattr(session.config, _SESSION_TEMP_ATTR, None)
    seen = getattr(session.config, _SESSION_TEMP_SEEN_ATTR, None)
    setattr(session.config, _SESSION_TEMP_SEEN_ATTR, None)
    path, saved = state
    tempfile.tempdir = saved
    for mirror in (path / "coordinator").glob("*/clean-mirror"):
        shutil.rmtree(mirror, ignore_errors=True)
    for log in (path / "coordinator").glob("*/overlay-run.identity.jsonl"):
        log.unlink(missing_ok=True)
    for dirpath, _dirs, _files in os.walk(path / "coordinator", topdown=False):
        try:
            os.rmdir(dirpath)
        except OSError:
            pass
    try:
        from coordinator_core.owner_mark import MARK_FILE

        left = sorted(p.name for p in path.iterdir() if p.name != MARK_FILE)
    except OSError:
        left = []
    for name in left[:20]:
        print(f"managed-temp: left in session Temp: {name}", file=sys.stderr)
        print(f"{MANAGED_TEMP_LEFT_BY_PREFIX}{_managed_temp_left_by(seen, name)}: {name}", file=sys.stderr)
    if left and int(exitstatus) == 0:
        from coordinator_core.testing.fs_containment import force_exit_status

        force_exit_status(
            session,
            pytest.ExitCode.TESTS_FAILED,
            f"{len(left)} entr{'y' if len(left) == 1 else 'ies'} left in session Temp {path}: {', '.join(left[:3])}"
            f"; {MANAGED_TEMP_LEFT_BY_PREFIX}{_managed_temp_left_by(seen, left[0])}: {left[0]}",
        )
    shutil.rmtree(path, ignore_errors=True)
    chosen = getattr(session.config, _CHOSEN_BASETEMP_ATTR, None)
    setattr(session.config, _CHOSEN_BASETEMP_ATTR, None)
    before = getattr(session.config, _ROOT_BEFORE_ATTR, None)
    setattr(session.config, _ROOT_BEFORE_ATTR, None)
    if before is None:
        return
    basetemps = {Path(str(b)) for b in (chosen, getattr(session.config.option, "basetemp", None)) if b}
    stranded = sorted(managed_temp_own_root_entries() - before - basetemps)
    for p in stranded[:20]:
        print(f"{MANAGED_TEMP_ROOT_LEFT_PREFIX}{p}", file=sys.stderr)
    if stranded and int(exitstatus) == 0:
        from coordinator_core.testing.fs_containment import force_exit_status

        force_exit_status(
            session,
            pytest.ExitCode.TESTS_FAILED,
            f"{len(stranded)} own-pid entr{'y' if len(stranded) == 1 else 'ies'} left under the coordinator "
            f"Temp root: {stranded[0]}",
        )
    for p in stranded:
        shutil.rmtree(p, ignore_errors=True)


_REAL_REGISTRY_DIR = Path(_REAL_SETTINGS_HOME) / "machine-local" if _REAL_SETTINGS_HOME else None
_REAL_REGISTRY_BEFORE: bytes | None = None
_REAL_REGISTRY_SNAPSHOT_TAKEN = False


@pytest.fixture(autouse=True)
def _fail_on_real_registry_write(request) -> Iterator[None]:
    """Fail a test whose own write added a throwaway path to the REAL registry.local.toml.

    Pinned to `_REAL_SETTINGS_HOME` (captured before the HOME quarantine), never
    `live_registry_dir()`, which would read the quarantine copy. Inert and loud when
    the real settings home is unresolvable.
    """
    if _REAL_REGISTRY_DIR is None:
        print("real-registry tripwire inert: _REAL_SETTINGS_HOME is unresolvable", file=sys.stderr)
        yield
        return
    from coordinator_core.testing.registry_sandbox import fail_on_registry_write

    yield from fail_on_registry_write(request, _REAL_REGISTRY_DIR)


_ENGINE_RECORDS_BEFORE: dict | None = None


def pytest_sessionstart(session: pytest.Session) -> None:
    global _ENGINE_RECORDS_BEFORE, _REAL_REGISTRY_BEFORE, _REAL_REGISTRY_SNAPSHOT_TAKEN
    managed_temp_session_start(session)
    _ENGINE_RECORDS_BEFORE = None
    _REAL_REGISTRY_SNAPSHOT_TAKEN = False
    if _REAL_REGISTRY_DIR is not None and not hasattr(session.config, "workerinput"):
        from coordinator_core.testing.registry_sandbox import snapshot_live_registry

        _REAL_REGISTRY_BEFORE = snapshot_live_registry(_REAL_REGISTRY_DIR)
        _REAL_REGISTRY_SNAPSHOT_TAKEN = True
    if hasattr(session.config, "workerinput") or not _REAL_SETTINGS_HOME:
        return
    if not (Path(_REAL_SETTINGS_HOME) / "machine-local" / "engine-records").is_dir():
        return
    _ENGINE_RECORDS_BEFORE = snapshot_engine_records(_REAL_SETTINGS_HOME)


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus) -> None:
    managed_temp_session_finish(session, exitstatus)
    if _REAL_REGISTRY_SNAPSHOT_TAKEN and _REAL_REGISTRY_DIR is not None:
        from coordinator_core.testing.registry_sandbox import (
            authored_registry_additions,
            snapshot_live_registry,
        )

        authored, detail = authored_registry_additions(
            _REAL_REGISTRY_BEFORE, snapshot_live_registry(_REAL_REGISTRY_DIR)
        )
        if authored:
            print(
                "real-registry tripwire FAILED: the session added throwaway paths to the REAL "
                f"registry.local.toml (left in place, never restored).{detail}",
                file=sys.stderr,
            )
            if int(session.exitstatus) == 0:
                from coordinator_core.testing.fs_containment import force_exit_status

                force_exit_status(
                    session,
                    pytest.ExitCode.TESTS_FAILED,
                    f"real-registry tripwire: throwaway paths added: {authored}",
                )
    if _ENGINE_RECORDS_BEFORE is None:
        return
    added_dirs, fixture, other = diff_engine_records(
        _ENGINE_RECORDS_BEFORE, snapshot_engine_records(_REAL_SETTINGS_HOME)
    )
    out = sys.stderr
    if other:
        print(f"engine-records tripwire (warning): non-fixture run ids added: {other}", file=out)
    if fixture:
        print(
            "engine-records tripwire FAILED: the suite added fixture run ids to the REAL "
            f"engine-records. added dirs: {added_dirs}; fixture run ids: {fixture}",
            file=out,
        )
        if int(session.exitstatus) == 0:
            from coordinator_core.testing.fs_containment import force_exit_status

            force_exit_status(
                session,
                pytest.ExitCode.TESTS_FAILED,
                f"engine-records tripwire: fixture run ids added to the real engine-records: {fixture}",
            )
