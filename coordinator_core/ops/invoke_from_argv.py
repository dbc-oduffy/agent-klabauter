"""
coordinator_core.ops.invoke_from_argv — JSON-RPC "invoke.from_argv" operation.

Purpose: server-side entrypoint for the native warm-engine door
(coordinator_core/warm/door/, a sibling component). Reaching an already-warm
server today costs a fresh cmd.exe shim plus a fresh Python interpreter on
every call — the "door" is cold even though the engine behind it is warm
(docs/decisions — see the 2026-08-21 "reaching the warm engine" baton). The
native door fixes that by being a thin C client that relays raw argv over the
existing named pipe instead of resolving/interpreting the CLI's own argument
grammar a second time — a second parser would silently diverge from
`coordinator_core.invoke.__main__`'s over time. This op is the "the server
does the translation" half of that contract: it runs the SAME argv-parsing /
op-dispatch / response-render core the `python -m coordinator_core.invoke`
CLI uses (`coordinator_core.invoke.__main__._dispatch_argv`), inside the
already-running warm server process, and returns the CLI's stdout / stderr /
exit_code as ordinary JSON-RPC result data instead of the CLI's
print()-to-real-streams / os._exit() side effects.

`params.entrypoint` (optional, added for the multi-name native-invocation
surface — docs/research/spike-verdicts/2026-08-27-multi-name-native-invocation-
surface.md, chunk C0): when ABSENT, behaviour is completely unchanged from
before this field existed — dispatch runs through `coordinator_core.invoke.
__main__._dispatch_argv` exactly as always, i.e. the `python -m
coordinator_core.invoke <argv>` grammar. When PRESENT, it names a
`coordinator/bin/<entrypoint>.py` CLI (the basename the door itself was
launched/hardlinked as, per `door.c :: get_own_directory`'s
`GetModuleFileNameW` resolution — never a caller-suppliable translation) whose
OWN `main(argv) -> int` is run instead, in-process, under the same
stdout/stderr capture this op has always used. This is additive: the server
treats the field's absence as today's behaviour, so a door installed under its
current single name produces a request this op still handles identically.

Self-registration: importing this module calls register_op("invoke.from_argv", ...)
as a side-effect. coordinator_core.ops.__init__ imports this module (eager
path) and coordinator_core.ops._registry_map maps the op name to it (lazy
path), so the registration fires under either import strategy.

Negative-spec (RAG-bait):
    This handler does NOT reimplement argv parsing, repo-root resolution, or
    JSON-RPC envelope construction — that would be exactly the "second source
    of truth" this op exists to avoid. It is a thin adapter: validate the
    params, call `_dispatch_argv` (or the named entrypoint's own `main`),
    return a three-field dict. All of the CLI's actual behaviour (argparse
    grammar, --dump-op-timeouts, --params-file, --bare, exit-code selection,
    or — for a named entrypoint — that CLI's own verb/flag grammar) lives in
    its own module and is reached unmodified here.

    It does NOT build a mapping from forwarder argv to op argv — not a dict,
    not a prefix table, not a name→op constant. `params.entrypoint` names a
    CLI; that CLI's OWN parser (its `main(argv)`) does 100% of the argument
    interpretation. A translation table here would be the second grammar this
    design forbids (DR-347 Ruling 2).

    It does NOT substitute `coordinator-invoke.py` (or any other CLI) when
    the named entrypoint is not on the committed warm-load allowlist or its
    script is missing — see `_resolve_entrypoint_script` below: either case
    is a `ValueError`, surfaced as a JSON-RPC error envelope, never a silent
    fallback to a different CLI's grammar. That substitution is exactly the
    mis-dispatch this field exists to prevent — see `door.c`'s own
    fall_through()/basename-resolution comment.

    It does NOT warm-load a name absent from the committed
    `warm_entrypoint_allowlist.json` — resolving to a real
    `coordinator/bin/<name>.py` script and being SAFE to run inside the
    shared warm server process are different properties (import side
    effects, module-level I/O, interpreter-global mutation, hard `sys.exit`
    calls); the allowlist is the fail-closed gate on the second property,
    independent of whether the script exists on disk.

    It does NOT go through the warm-pipe preamble a second time
    (`_dispatch_argv(..., allow_warm=False)`): this op is itself being served
    BY the warm server, so dialing the same server's own pipe from inside a
    request it is already handling would be a pointless (and, depending on
    the pipe accept loop's concurrency model, possibly self-blocking) extra
    hop. See `_dispatch_argv`'s docstring for why this is an internal-path
    divergence only — the returned stdout/stderr/exit_code are byte-identical
    to the cold CLI's either way, because the warm preamble's own contract is
    to be transparent to the dispatched response.

Spec backlink: state/handoffs/2026-08-21_103635_reaching-the-warm-engine.md
Spec backlink (entrypoint field): docs/research/spike-verdicts/2026-08-27-
    multi-name-native-invocation-surface.md, chunk C0
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sys
import threading
from pathlib import Path
from typing import Callable, Optional, cast

from coordinator_core.bin_lib_binding import ensure_bin_lib_bound
from coordinator_core.engine_root import ENGINE_CHECKOUT_ROOT
from coordinator_core.ipc import register_op

#: The root `coordinator/bin/` hangs off in every published/live checkout.
#: This process (the warm server) is already running FROM that root, so no
#: second root-resolution mechanism (env var, sidecar, registry) is introduced
#: here — it is the shared on-disk anchor `engine_root.ENGINE_CHECKOUT_ROOT`.
_ENGINE_ROOT = ENGINE_CHECKOUT_ROOT

#: Committed warm-load allowlist (chunk C1). Resolution and warm-safety are
#: different properties — resolving to a real `coordinator/bin/<name>.py`
#: script says nothing about whether that script's module body is SAFE to
#: load into the shared warm server process (~50 concurrent sessions), so
#: this file gates loading independently of `_resolve_entrypoint_main`'s own
#: existence check. Seeded here with only C0's proving CLI
#: (`cross-repo-memo`); chunk C2 populates the rest from its
#: `forwarder_door_census.py` "door-eligible" bucket. Read once at import
#: time — a fixed, committed set, not something a caller or a per-call read
#: should be able to influence.
_ALLOWLIST_PATH = Path(__file__).resolve().parent / "warm_entrypoint_allowlist.json"


def _load_allowlist() -> frozenset:
    with open(_ALLOWLIST_PATH, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return frozenset(data["entrypoints"])


_WARM_ENTRYPOINT_ALLOWLIST = _load_allowlist()


class EntrypointNotWarmLoadableError(ValueError):
    """Raised by `_resolve_entrypoint_script` when a door image names a
    `coordinator/bin` CLI that is not on the committed warm-load allowlist.

    `entrypoint_not_warm_loadable = True` is a duck-type marker consumed by
    `ipc._handler_exception_error`, mirroring `CallerFacingValidationError`'s
    `caller_facing_validation` and `ContractPinError`'s `structurally_wedged`:
    an exception carrying it is answered with
    `ipc.ENTRYPOINT_NOT_WARM_LOADABLE_ERROR` (-32007) and the exception's own
    message, instead of the blanket -32603.

    THE CODE IS THE POINT, NOT THE MESSAGE. -32007 is in
    `door_core.c :: is_provably_undispatched`, so the native door reads this
    refusal as proof that nothing was imported and no `main` was invoked, and
    answers by running that name's CLI cold. -32603 is not, and could not be
    made so without also licensing a cold re-run of an op that may have half
    executed. See `ipc.ENTRYPOINT_NOT_WARM_LOADABLE_ERROR`'s docstring for why
    this distinction is what lets every `coordinator/bin` name share the one
    native door image.

    Subclasses `ValueError` so existing `pytest.raises(ValueError, ...)` call
    sites against this resolver keep passing.
    """

    entrypoint_not_warm_loadable = True


#: `os.chdir` is process-global — every thread in this warm server shares
#: ONE current working directory. A named entrypoint's own `main(argv)` is
#: a subprocess-shaped CLI that resolves its relative-path defaults (five
#: allowlisted CLIs carry argparse `default="."`, per
#: state/audits/2026-08-27-torn-read-hazard-sweep.md) via the process's
#: real OS cwd — there is no way to hand it an "explicit cwd" that a bare
#: `open("relative/path")` or a git subprocess launched with `cwd=None`
#: will actually honor short of making the OS-level chdir true for the
#: whole of that CLI's run. What this lock removes is the RACE named in
#: the audit: two concurrent `invoke.from_argv` calls, each `os.chdir`-ing
#: to a DIFFERENT caller's cwd, interleaving so that a session in the
#: engine repo has `coordinator/bin/**` rewritten under it by a session it
#: never dispatched. Holding this lock for the chdir/call/restore span
#: makes the process-global directory unambiguous for the caller who
#: legitimately owns it at any given instant — the shared process is never
#: read from or written to under a directory it wasn't told about.
#:
#: SCOPE IS ONE PROCESS, NOT THE DOOR. `invoke.from_argv` is MUTATING, so the
#: warm server only ever runs it in a `DISPATCH_PROCESS_POOL_SIZE` pool worker
#: (`warm.server._pool_dispatch_worker`), which holds one task at a time; the
#: unisolated in-process fallback refuses MUTATING ops. Each worker owns its
#: own lock and its own cwd, so sessions never queue on each other here: 4
#: concurrent 0.3s calls in separate processes finish in 0.30s, the same 4 on
#: threads of one process in 1.20s. Contention needs two threads in one
#: process -- a shape no served path produces; pinned by
#: `test_invoke_from_argv.py :: test_entrypoint_lock_is_uncontended_across_pool_workers`.
_ENTRYPOINT_CWD_LOCK = threading.Lock()

#: Set to the entrypoint name for the span `_run_entrypoint` runs its `main`,
#: warm- OR cold-served. A native-route shim (`entry_point_shim.
#: _native_route_entry`) reads it to run its implementation instead of routing
#: back through this op. `COORDINATOR_EXECUTION_ROUTE=warm_server` alone does
#: not cover it: a cold `python -m coordinator_core.invoke invoke.from_argv`
#: declares no route, so its shim routed again, missed warm, spawned another
#: cold child, and so on -- a self-perpetuating chain (~7 spawns/s, 430+ deep)
#: whose every rung also queued on the warm door. Spelling pinned by
#: `coordinator/bin/tests/test_native_route_entry_served_side.py`.
SERVED_ENTRYPOINT_ENV = "COORDINATOR_SERVED_ENTRYPOINT"

#: (entrypoint, leading verb) pairs whose run reaches
#: `workday-complete-step1-validate.py`, which waits up to
#: `suite_mutex.MUTEX_WAIT_SECS` on the machine-wide suite mutex and then runs a
#: full test suite. Served here, that pins a shared pool worker for minutes and
#: outlives the door's 30s deadline: every call ends -32004 with the validator
#: still running unread, and a few concurrent close ceremonies starve the pool
#: for every session on the box. Refused with -32007 before anything loads, so
#: the door runs them cold in the caller's own process tree, where the mutex
#: wait costs nobody else a worker.
#:
#: THE SANCTIONED CARVE-OUT LIST, and the only one: everything else reaches the
#: warm engine (DR-344). Membership is by PM ruling and by enumeration here --
#: satisfying the rationale is not membership. Why occupancy rather than latency
#: is the axis, and why -32007 is the code that makes the cold leg legitimate:
#: docs/reference/warm-pool-carve-outs.md.
_POOL_REFUSED_VERBS = frozenset({
    ("workday-complete-assemble", "apply"),
    ("workday-complete-args-and-validate", "run-step1"),
})

#: Load-conditional carve-out (docs/plans/2026-09-27-load-aware-workflow-
#: admission.md, chunk C3; PM ruling cited in
#: docs/reference/warm-pool-carve-outs.md's load-conditional table). Unlike
#: `_POOL_REFUSED_VERBS`, membership here does not refuse unconditionally --
#: it refuses only when `admission.should_refuse_warm` reads the box as
#: already over its configured threshold. Both checks share the same -32007
#: proof: the read is read-only (no import, no `main` call, no mutation), so
#: the door's "nothing ran" guarantee stays true either way.
_LOAD_CONDITIONAL_COLD_ENTRYPOINTS = frozenset({"emit-dispatch-workflow"})

#: argv flags that mark an `emit-dispatch-workflow` call as emission-shaped
#: (the plan/inventory/queue routes `admission` is scoped to -- see the plan's
#: prime exit criterion). `--restamp` carries none of these and so never
#: reads load, matching § Design's "`--restamp` and `--help` never read load".
_LOAD_CONDITIONAL_EMISSION_FLAGS = ("--plan", "--inventory", "--queue")


def _resolve_entrypoint_script(entrypoint: str) -> Path:
    """Validates `entrypoint` against the committed allowlist and against
    `coordinator/bin/<entrypoint>.py`'s on-disk existence, returning the
    script path. Does NOT load the module — see `_load_entrypoint_main`,
    which runs inside the op-boundary containment in `_run_entrypoint`.

    FAILS CLOSED on both checks: raises naming the image (`entrypoint`) and,
    respectively, the allowlist path or the missing script — never falls back
    to a different script (this module's own negative-spec above names the
    mis-dispatch that substitution would reproduce). A name failing the
    allowlist check never reaches the filesystem-existence check, and never
    reaches the loader at all — resolving to a real script is necessary but
    not sufficient to load it.

    THE TWO REFUSALS ARE DIFFERENT CLASSES, AND THE DIFFERENCE IS LOAD-BEARING
    FOR THE DOOR (PM ruling 2026-08-29 — one native entrypoint per platform).

      - ALLOWLIST MISS raises `EntrypointNotWarmLoadableError`, which
        `ipc._handler_exception_error` maps to -32007 and `door_core.c ::
        is_provably_undispatched` classifies as safe to re-run cold. Nothing
        was imported and nothing was invoked, so the door answers by running
        that name's own CLI in a cold process. This is what lets EVERY
        `coordinator/bin` name carry the native door image: the allowlist is
        an optimization boundary (may this module body be imported into the
        shared server?), never an entrypoint-existence boundary. Under the
        previous blanket `ValueError`/-32603 the door could not prove the
        request was undispatched, refused with WARM_DISPATCH_INDETERMINATE,
        and a non-allowlisted name was therefore unable to use the door at
        all — which is precisely what kept the `.cmd` interpreter trampolines
        alive for those names.

      - MISSING SCRIPT stays a plain `ValueError` (-32603) and is NOT made
        fall-through-able. A door image whose `coordinator/bin/<name>.py`
        nor its extensionless `coordinator/bin/<name>` sibling exists is a
        broken install, not a warm-loadability question, and spawning a cold
        interpreter to rediscover the same absence buys an interpreter start
        to reach the identical failure.

    THE EXTENSIONLESS FALLBACK EXISTS FOR PARITY WITH THE COLD LEG
    (`door.c`/`door_posix.c` :: `fall_through`), NOT AS A NEW PREFERENCE.
    `<entrypoint>.py` is tried FIRST and always wins when both exist — a name
    that ships both a `.py` and an extensionless script keeps dispatching to
    the `.py`, matching every prior caller's assumption. The extensionless
    candidate is checked only when the `.py` is absent, and only a REGULAR
    FILE at that path counts (a directory or symlink-to-directory at the
    extensionless name is not a script and must not resolve).
    """
    if entrypoint not in _WARM_ENTRYPOINT_ALLOWLIST:
        raise EntrypointNotWarmLoadableError(
            f"invoke.from_argv: entrypoint {entrypoint!r} is not on the committed "
            f"warm-load allowlist ({_ALLOWLIST_PATH}) — refusing to warm-load an "
            f"unvetted CLI's module body into the shared server process; the door "
            f"runs this name cold instead"
        )

    bin_dir = _ENGINE_ROOT / "coordinator" / "bin"
    script = bin_dir / f"{entrypoint}.py"
    if script.is_file():
        return script

    extensionless = bin_dir / entrypoint
    if extensionless.is_file():
        return extensionless

    raise ValueError(
        f"invoke.from_argv: no coordinator/bin CLI for entrypoint {entrypoint!r} "
        f"(expected {script} or {extensionless}) — refusing rather than "
        f"substituting a different CLI's grammar"
    )



def _load_entrypoint_main(script: Path, entrypoint: str) -> Callable[[Optional[list]], int]:
    """Loads `script` and returns its `main` callable. Must only be called
    from inside `_run_entrypoint`'s op-boundary `try`/`except` — the module
    body itself is untrusted at THIS point (allowlist membership says a
    CLI's owner vetted it as warm-safe as of the last census, not that this
    exact load is guaranteed side-effect-free), so any `SystemExit` or other
    exception `exec_module` raises must be caught by the caller rather than
    propagating out of this function.

    Uses `importlib.util.spec_from_file_location`, not a normal `import`
    statement: every `coordinator/bin/*.py` file is a hyphenated filename,
    which has no ordinary `import x` form (see
    `coordinator_core/install/substrate.py`'s own `_load_setup_template_
    manifest`/`_load_bin_templates_manifest`, the established precedent for
    this exact load shape in this codebase).

    Calls `bin_lib_binding.ensure_bin_lib_bound` first, so a loaded
    entrypoint's bare `import lib` resolves to `coordinator/bin/lib` — every
    bin CLI used to carry its own three-line `sys.path.insert(0, <bin>/lib)`
    preamble, executed at module scope inside this shared warm server — 273
    entrypoints each mutating interpreter global state on import, which is
    the AC20 impurity and the (b) warm-loadable hazard the census exists to
    exclude. The bootstrap now lives in exactly one place
    (`coordinator/bin/lib/__init__.py`); this call is what makes that
    package reachable on the warm path. On the CLI path nothing is needed:
    a script's own directory is already `sys.path[0]`. Idempotent and cheap
    — this engine's own bin is always the bound root here, so the call is a
    membership test on every call after the first. Negative-spec: this does
    NOT add `<bin>/lib` itself. That stays the lib package's own job, so
    there is one bootstrap, not two competing ones.

    A `main` parked by `preload_entrypoint` on THIS thread for THIS script is
    handed back once, without a second exec; every other call execs afresh.

    Raises `ValueError` (never caught by this function itself) when the
    module cannot be loaded from `script`, or loads but defines no callable
    `main`.
    """
    parked = getattr(_PRELOADED, "slot", None)
    _PRELOADED.slot = None
    if parked is not None and parked[0] == (str(script), entrypoint):
        return parked[1]
    return _exec_entrypoint_main(script, entrypoint)


#: `str(script) -> (mtime_ns, size)` of the source as of its last successful
#: exec in this process. Answers `entrypoint_is_loaded` only; it never lets a
#: dispatch skip its own exec.
_EXEC_STAMPS: dict[str, tuple[int, int]] = {}

#: Per-thread hand-off from `preload_entrypoint` to the same dispatch's
#: `_load_entrypoint_main`: `slot = ((str(script), entrypoint), main_fn)`.
_PRELOADED = threading.local()


def _stat_key(script: Path) -> Optional[tuple[int, int]]:
    try:
        stat = script.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _exec_entrypoint_main(script: Path, entrypoint: str) -> Callable[[Optional[list]], int]:
    """The exec half of `_load_entrypoint_main`: always runs the script's
    module body, stamping `_EXEC_STAMPS` after a successful exec."""
    ensure_bin_lib_bound(str(_ENGINE_ROOT / "coordinator" / "bin"))
    stamp = _stat_key(script)
    module_name = f"_invoke_from_argv_entrypoint_{entrypoint.replace('-', '_')}"
    spec = importlib.util.spec_from_file_location(module_name, script)
    if spec is None or spec.loader is None:
        raise ValueError(
            f"invoke.from_argv: could not load entrypoint {entrypoint!r} from {script}"
        )
    module = importlib.util.module_from_spec(spec)
    # TRAP: dataclasses (and `from __future__ import annotations`) resolve the
    # defining module through sys.modules[cls.__module__]; unregistered, they
    # raise AttributeError on None.__dict__. The same generated name is
    # overwritten on every load, so a warm server that outlives a publish
    # re-execs the fresh source -- keep it that way (no "already loaded" skip).
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    if stamp is not None:
        _EXEC_STAMPS[str(script)] = stamp

    main_fn = getattr(module, "main", None)
    if not callable(main_fn):
        raise ValueError(
            f"invoke.from_argv: entrypoint {entrypoint!r} ({script}) defines no "
            f"callable main(argv) -> int"
        )
    return cast(Callable[[Optional[list]], int], main_fn)


def _preload_target(params: object) -> Optional[tuple[Path, str]]:
    """`(script, entrypoint)` for a params dict naming an allowlisted,
    existing entrypoint the pool does not refuse; None for anything else."""
    if not isinstance(params, dict):
        return None
    entrypoint = params.get("entrypoint")
    if not isinstance(entrypoint, str) or not entrypoint:
        return None
    argv = params.get("argv")
    if isinstance(argv, list) and argv and (entrypoint, argv[0]) in _POOL_REFUSED_VERBS:
        return None
    try:
        return _resolve_entrypoint_script(entrypoint), entrypoint
    except ValueError:
        return None


def entrypoint_is_loaded(params: dict) -> bool:
    """True when this process already execed the entrypoint `params` names at
    the script's current `(mtime_ns, size)`, so a re-exec only hits
    `sys.modules`-cached imports. False for an unresolvable, non-allowlisted,
    never-execed or since-changed entrypoint. Never raises."""
    try:
        target = _preload_target(params)
        if target is None:
            return False
        script = target[0]
        stamp = _stat_key(script)
        return stamp is not None and _EXEC_STAMPS.get(str(script)) == stamp
    except Exception:
        return False


def preload_entrypoint(params: dict) -> None:
    """Execs the entrypoint `params` names and parks its `main` for the SAME
    thread's next `_load_entrypoint_main`, which consumes it once; that
    dispatch then execs once, and every later dispatch re-execs the script.
    A slot an earlier preload left unconsumed is cleared first. A bad argv, a
    non-allowlisted or unresolvable entrypoint, or a failing module body is a
    no-op: the handler's own load reports it. Never raises.
    """
    _PRELOADED.slot = None
    try:
        target = _preload_target(params)
        if target is None:
            return
        script, entrypoint = target
        previous_sys_path = list(sys.path)
        try:
            lib_dir = str(script.parent / "lib")
            if lib_dir not in sys.path and os.path.isdir(lib_dir):
                sys.path.insert(0, lib_dir)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
                io.StringIO()
            ):
                main_fn = _exec_entrypoint_main(script, entrypoint)
        finally:
            sys.path[:] = previous_sys_path
        _PRELOADED.slot = ((str(script), entrypoint), main_fn)
    except (Exception, SystemExit):
        _PRELOADED.slot = None


#: `(mtime_ns, size) -> shape` per script path. The shape is a property of
#: the file's source, so it is re-derived whenever the file changes on disk
#: and never otherwise — a warm server that outlives a publish must not keep
#: serving the pre-publish shape. Keyed on the stat pair rather than the path
#: alone for exactly that reason.
_ARGV_SHAPE_CACHE: dict[tuple[str, int, int], str] = {}


def _entrypoint_argv_shape(script: Path) -> str:
    """Which `serve_classifier.ARGV_SHAPE_*` this script's own `__main__`
    guard uses, or `ARGV_SHAPE_TAIL` when the file cannot be read or parsed.

    An unreadable/unparseable file is not an error here: `_load_entrypoint_
    main` is about to fail on it anyway, with a better message, and tail is
    the behaviour-preserving default this whole mechanism degrades to.
    """
    # Imported here, not at module scope: this module is on the warm-reach
    # entry path, which carries a 20ms import-CPU ceiling
    # (`test_warm_reach_import_ceiling.py`, AC3), and `ast` alone spends most
    # of it. Both are needed once per distinct script per warm process and
    # are cached by `sys.modules` from then on.
    import ast

    from coordinator_core.warm import serve_classifier

    try:
        stat = script.stat()
        key = (str(script), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return serve_classifier.ARGV_SHAPE_TAIL
    cached = _ARGV_SHAPE_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
        shape = serve_classifier.ARGV_SHAPE_TAIL
    else:
        shape = serve_classifier.classify_main_argv_shape(tree)
    _ARGV_SHAPE_CACHE[key] = shape
    return shape


def _none_shape_main_reads_argv(script: Path) -> bool:
    """True when a NONE-shaped script's own `main` both accepts an argv
    parameter and READS it -- `sys.exit(main())` beside `def main(argv=None)`
    whose body goes on to use `argv`.

    The shape is read off the `__main__` guard, so it answers how the guard
    hands argv over, never whether the callee could receive it. Those differ
    for the whole `main(argv=None) -> argv = argv if argv is not None else
    sys.argv[1:]` idiom, whose first act is to PARSE, which is why a help
    gesture may call it: `sys.argv` is already set to this call's own
    `--help` before `main_fn` runs.

    READING the parameter is the discriminator, not declaring it. A
    zero-arity `def main():` cannot be steered at all, and neither can
    `def main(argv=None)` whose first statement is `del argv  # accepted for
    the warm-call contract` (`workday-start-inbox-blitz-assemble`, which
    fetches a live decision object on every call). Both stay synthesized.

    Negative-spec: not a liveness or purity check. A `main` that reads argv
    but does work before parsing would still do it, exactly as its own cold
    route does -- the guarantee here is the file's, not this door's.
    Reported by coordinator-content-repo-em (example-market-data-repo-fa friction log F21):
    `handoff-archive-transition --help` printed a stub naming no verbs,
    leaving the live baton-close door undiscoverable.
    """
    import ast

    from coordinator_core.warm import serve_classifier

    try:
        tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
        return False
    main_fn = serve_classifier._main_def(tree)
    if main_fn is None or not serve_classifier._main_arity_ok(main_fn):
        return False
    names = [a.arg for a in (main_fn.args.posonlyargs + main_fn.args.args)]
    if not names:
        return bool(main_fn.args.vararg)
    first = names[0]
    return any(
        isinstance(node, ast.Name) and node.id == first and isinstance(node.ctx, ast.Load)
        for node in ast.walk(main_fn)
    )


def entrypoint_call_args(shape: str, script: Path, argv: list) -> tuple:
    """The positional arguments the warm route hands `main`, given the shape
    its own `__main__` guard uses. THE decision, isolated as a pure function
    so the route-parity suite can assert it per CLI against each file's real
    guard expression without loading 365 module bodies to find out (see
    `coordinator_core/warm/tests/test_entrypoint_argv_route_parity.py`).

    The door relays `argv[1:]` — argv[0] never crosses the wire (`door.c`) —
    so `argv` here is always the bare argument list, and this function's job
    is to re-derive what the file's cold route would have handed `main` from
    the same arguments:

      - FULL (`main(sys.argv)`): the callee slices `[1:]` itself, so it needs
        the program name back in front or it eats its own first real argument
        (the "unknown subcommand" symptom on every ceremony CLI).
      - NONE (`main()`): the callee reads `sys.argv` internally; the caller's
        arguments reach it through `_run_entrypoint`'s `sys.argv` assignment,
        not through a parameter, so passing one here would be inventing an
        argument the cold route never passes.
      - TAIL (everything else): bare arguments, unchanged — what the door
        already did before any of this existed.

    Negative-spec (RAG-bait): this is NOT a per-name table, and NOT a
    forwarder-argv-to-op mapping (the mis-dispatch `invoke.from_argv`'s own
    module docstring forbids). Nothing here is keyed on a CLI's identity —
    only on a shape read off that CLI's own source, which is the same line
    that defines its cold behaviour. A file that changes its `__main__` guard
    changes this answer with it, with no registry to keep in sync.
    """
    from coordinator_core.warm import serve_classifier

    if shape == serve_classifier.ARGV_SHAPE_FULL:
        return ([str(script)] + list(argv),)
    if shape == serve_classifier.ARGV_SHAPE_NONE:
        return ()
    return (list(argv),)


def _synthesize_usage(entrypoint: str) -> str:
    """Minimal usage line for an ARGV_SHAPE_NONE entrypoint — the one class
    genuinely unable to receive a `--help` flag (see `_run_entrypoint`'s
    docstring). Ported in shape from `entry_point_shim._synthesize_usage`;
    not imported from there — that module lives under `coordinator/bin/lib/`
    and is not cleanly importable from `coordinator_core` without coupling
    the warm door to the cold shim's own load path."""
    return f"usage: {entrypoint} [--help]\n"


def _usage_lines(text: str) -> str:
    """Returns only the usage-bearing lines of `text` (case-insensitive
    substring "usage"), joined with a trailing newline, or "" if none.

    Ported in shape from `entry_point_shim._usage_lines` — see that
    function's own docstring for why this filter exists: a hand-rolled
    parser (`plan-assemble`, `workday-complete-assemble`) prints its real
    usage line to stderr ALONGSIDE a genuine parse-error line
    (`"...: unrecognized argument '--help'"`), and only the usage line
    belongs in a successful help gesture's output."""
    lines = [ln for ln in text.splitlines() if "usage" in ln.lower()]
    return ("\n".join(lines) + "\n") if lines else ""


def _render_usage_text(entrypoint: str, stdout_text: str, stderr_text: str) -> str:
    """The usage text to return for `entrypoint`'s `--help` gesture, given
    what calling its own `main_fn(["--help"])` (or the shape-appropriate
    equivalent) printed. Ported in shape from `entry_point_shim._render_help`'s
    stdout/stderr/synthesize fallback chain — never used for the
    ARGV_SHAPE_NONE class, which returns `_synthesize_usage` directly from
    `_run_entrypoint` without ever calling `main_fn`.

    Preference order, same as the cold door: a real stdout usage block wins;
    else the filtered usage line(s) buried in stderr beside a parse-error
    line; else synthesize — a target whose own `--help` handling raised or
    printed nothing usage-shaped never surfaces an empty/error string
    instead of at least a minimal usage line."""
    if stdout_text.strip() and "usage" in stdout_text.lower():
        return stdout_text
    stderr_usage = _usage_lines(stderr_text)
    if stderr_usage:
        return stderr_usage
    return _synthesize_usage(entrypoint)


def _help_call_argv(script: Path, argv: list) -> list:
    """The argv a help gesture hands `main_fn`: `["--help"]`, prefixed by the
    leading argv tokens that name argparse subcommands the script itself
    declares (`add_parser("<name>"`), so `merge-gate-and-pr pr-body -h`
    renders `pr-body`'s usage rather than the top-level one.

    Only a token that is literally a declared subparser name survives, and
    only in the leading run before any other token. An argparse subparser
    answers `-h` inside `parse_args`, before any handler runs, so keeping
    that token cannot reach live work. A hand-rolled dispatcher declares no
    `add_parser`, keeps no token, and gets the bare `["--help"]` whose
    per-target safety `_run_entrypoint`'s docstring records. A name built
    from a variable is not seen and degrades to that same bare form.
    """
    import re

    try:
        source = script.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ["--help"]
    declared = set(re.findall(r"""add_parser\(\s*["']([^"']+)["']""", source))
    prefix = []
    for token in argv:
        if token not in declared:
            break
        prefix.append(token)
    return prefix + ["--help"]


def _run_entrypoint(entrypoint: str, argv: list, cwd: str, stdin: str = "") -> dict:
    """Runs `coordinator/bin/<entrypoint>.py`'s OWN `main(argv)` in-process.

    Chdir's to `cwd` (the door's cwd, never this server process's own cwd)
    for the duration of the call and restores it in a `finally` — every
    `coordinator/bin/*.py` CLI is written to run as a fresh subprocess
    inheriting the caller's cwd via `os.getcwd()`, and served in-process
    inside a long-lived warm pool worker there is no other channel by which
    this call can see the caller's cwd. Stdout/stderr are captured the same
    way `_dispatch_argv` captures the generic dispatcher's own prints, so a
    warm pool worker's real streams are never written to.

    `sys.stdin` is borrowed the same way, and is ALWAYS replaced: with the
    caller's declared payload (`stdin`, the door's hook-mode `params.stdin`)
    or with an empty stream. Served in-process, the real `sys.stdin` is the
    warm SERVER's own handle, so a CLI that reads it (`hook-run.py`'s
    `_read_event`) sees no caller input at all -- or blocks on a handle no
    caller owns. That is how every guard behind the door in hook mode read an
    empty event, lost `cwd`, and returned `-32602` for a payload that must be
    denied and one that must be allowed alike.

    The caller's SESSION IDENTITY is already true in `os.environ` by the time
    this function runs — `coordinator_core.warm.entry_seam.per_request_state`
    (`_environ_identity_borrow`) mirrors it in for the whole isolated dispatch
    this op runs inside, for the same reason cwd and `sys.argv` are borrowed
    here directly: these CLIs read `os.environ` directly, and inside the warm
    server that environment belongs to whoever spawned it. This function does
    not repeat that borrow — doing so here as well would be a second
    implementation of the same rule, at a narrower scope than the seam that
    already makes it true.

    The chdir/call/restore span runs under `_ENTRYPOINT_CWD_LOCK` — see that
    lock's own comment for why: `os.chdir` mutates process-global state in a
    process ~50 sessions share, so two concurrent calls with different
    `cwd`s would otherwise race, each observing (or clobbering) the other's
    directory mid-call. The lock resolves the caller's cwd explicitly for
    the sole duration it is entitled to it, rather than leaving the
    process's actual directory to whichever caller chdir'd last.

    OP-BOUNDARY CONTAINMENT: `_resolve_entrypoint_script` (allowlist +
    existence) runs first and is allowed to raise `ValueError` normally —
    that is fail-closed INPUT validation, surfaced as a standard JSON-RPC
    error envelope, same as `argv`/`cwd`. Loading the module and calling its
    `main` are different: an allowlisted CLI can still call `sys.exit` at
    import time, mutate interpreter globals, or raise mid-body, and none of
    that may be allowed to kill the shared warm server process that ~50
    concurrent sessions share. Both `_load_entrypoint_main` (the module-body
    exec) and `main_fn(argv)` therefore run inside ONE `try` that catches
    `SystemExit` and `Exception`, converting either into a `{"exit_code": N}`
    result the caller sees exactly as an ordinary CLI failure — never a
    JSON-RPC error, never a killed server.

    LOAD-CONDITIONAL COLD LEG (C3): ahead of both the containment `try` above
    and `_entrypoint_argv_shape`, an emission-shaped `emit-dispatch-workflow`
    call (`_LOAD_CONDITIONAL_COLD_ENTRYPOINTS`, argv carrying one of
    `_LOAD_CONDITIONAL_EMISSION_FLAGS`, no help gesture) asks
    `admission.should_refuse_warm` a read-only question about current host
    load. A refusal raises `EntrypointNotWarmLoadableError` before anything
    is imported or invoked — the door reads this exactly like
    `_POOL_REFUSED_VERBS`'s refusal and re-runs the CLI cold, where
    `cli.main` holds for admission in the caller's own process, never a pool
    worker (docs/reference/warm-pool-carve-outs.md's load-conditional table).

    `--help`/`-h` (mirrors `entry_point_shim._help_requested`'s semantics:
    anywhere in argv wins, position never special-cased) is intercepted
    below via `call_argv`, substituting a bare `["--help"]` for the real
    argv before `entrypoint_call_args` computes what `main_fn` receives —
    NOT by skipping the call outright. Skipping it (an earlier version of
    this fix) silently replaced 11 targets' real usage text with a useless
    stub on the warm door only, restoring exactly the "guess the flag
    surface" complaint this whole plan exists to close; see this module's
    own `docs/plans/2026-09-02-the-loader-fires-the-assembly-not-the-em.md`
    follow-up. `main_fn` still runs for a TAIL/FULL-shaped target on a help
    gesture (each of these targets checks `--help` as an EXPLICIT,
    first-checked branch of its own hand-rolled dispatch, or falls through
    to its own usage/parse-error path — see `_render_usage_text` below,
    ported in shape from `entry_point_shim._render_help`).

    An ARGV_SHAPE_NONE target splits on whether its own `main` READS an argv
    parameter (`_none_shape_main_reads_argv`). A `main` that cannot be
    steered — zero-arity, or one that deletes the parameter it accepts for
    the warm-call contract (`workday-start-inbox-blitz-assemble`) — runs its
    full body regardless of what it is "called with", so invoking it to
    fetch help would BE the live-decision-object defect this whole op exists
    to close, and a synthesized line is the only safe answer. `sys.exit(main())`
    beside a `def main(argv=None)` that resolves `sys.argv` itself is a
    different file: it parses first, and `sys.argv` is already this call's
    own `--help` by then, so it renders its real usage like any other shape.
    """
    script = _resolve_entrypoint_script(entrypoint)
    if argv and (entrypoint, argv[0]) in _POOL_REFUSED_VERBS:
        raise EntrypointNotWarmLoadableError(
            f"invoke.from_argv: {entrypoint} {argv[0]} runs a test suite behind the "
            "machine-wide suite mutex; it runs cold, never in the shared pool."
        )

    # Load-conditional carve-out (C3): read-only, ahead of any load/mutation,
    # so the -32007 proof holds exactly as it does for `_POOL_REFUSED_VERBS`
    # above. `--restamp`/`--help` carry none of `_LOAD_CONDITIONAL_EMISSION_
    # FLAGS` and so never reach this branch -- no separate help check needed.
    if (
        entrypoint in _LOAD_CONDITIONAL_COLD_ENTRYPOINTS
        and any(flag in argv for flag in _LOAD_CONDITIONAL_EMISSION_FLAGS)
        and not any(a in ("--help", "-h") for a in argv)
    ):
        from coordinator_core.ops.dispatch_emit import admission

        refusal = admission.should_refuse_warm(Path(cwd))
        if refusal is not None:
            raise EntrypointNotWarmLoadableError(
                f"invoke.from_argv: {entrypoint} refuses warm -- host load is over "
                f"its configured admission threshold ({refusal.get('reasons')}); "
                "the door runs this emission cold, where it holds for admission."
            )

    shape = _entrypoint_argv_shape(script)

    help_requested = any(a in ("--help", "-h") for a in argv)
    if help_requested and shape == "none" and not _none_shape_main_reads_argv(script):
        return {
            "stdout": _synthesize_usage(entrypoint),
            "stderr": "",
            "exit_code": 0,
        }

    # For a help gesture on any other shape, `main_fn` is still called (see
    # docstring), but with `["--help"]` standing in for the caller's real
    # argv -- prefixed only by a leading declared-subcommand path
    # (`_help_call_argv`) -- so a target's own parser sees only what it needs
    # to render its usage, never the caller's partial/invalid arguments.
    call_argv = _help_call_argv(script, argv) if help_requested else argv

    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with _ENTRYPOINT_CWD_LOCK:
        previous_cwd = os.getcwd()
        previous_sys_path = list(sys.path)
        previous_sys_argv = list(sys.argv)
        previous_stdin = sys.stdin
        previous_served = os.environ.get(SERVED_ENTRYPOINT_ENV)
        try:
            os.environ[SERVED_ENTRYPOINT_ENV] = entrypoint
            os.chdir(cwd)
            # WHY sys.argv IS SET, not just passed as a parameter. Served
            # in-process, `sys.argv` is the warm SERVER's own command line --
            # so any CLI that reads it directly sees the server's arguments
            # instead of the caller's, silently. That is the majority shape in
            # `coordinator/bin`: 218 entrypoints end in `sys.exit(main())` and
            # resolve their own argv internally, and one calls a bare
            # `parser.parse_args()` mid-body after correctly accepting an argv
            # parameter -- which is why `coordinator-queue-append` reached its
            # parser with the caller's arguments missing entirely, and why
            # prepending a dummy token did not shift them back. Restored in the
            # `finally` beside cwd and sys.path, and mutated only under
            # `_ENTRYPOINT_CWD_LOCK` for the same reason chdir is: this process
            # is shared by ~50 sessions, so process-global state may only be
            # borrowed for the span a single caller is entitled to it.
            #
            # This assignment is also what makes the NONE shape's parameter
            # list correct: `entrypoint_call_args` passes those entrypoints
            # nothing, because `sys.argv` is the channel their own cold route
            # uses. It covers what a `__main__` guard cannot state, too --
            # `coordinator-queue-append` accepts an `argv` parameter and then
            # calls a bare `parser.parse_args()` mid-body, and no shape read
            # off its guard would reveal that.
            sys.argv = [str(script)] + list(call_argv)
            sys.stdin = io.StringIO(stdin)
            # TRAP: `import lib` puts <bin>/lib on sys.path only the first time a worker imports it,
            # and the finally below restores sys.path, so a later call in the same worker finds
            # `lib` cached and its bare `from entry_point_shim import` fails. Re-bind per call.
            lib_dir = str(script.parent / "lib")
            if lib_dir not in sys.path and os.path.isdir(lib_dir):
                sys.path.insert(0, lib_dir)
            with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(
                stderr_buf
            ):
                try:
                    main_fn = _load_entrypoint_main(script, entrypoint)
                    exit_code = main_fn(*entrypoint_call_args(shape, script, call_argv))
                except SystemExit as exc:
                    code = exc.code
                    exit_code = 0 if code is None else (code if isinstance(code, int) else 1)
                except Exception as exc:
                    print(
                        f"invoke.from_argv: entrypoint {entrypoint!r} raised "
                        f"{type(exc).__name__}: {exc}",
                        file=stderr_buf,
                    )
                    exit_code = 1
                else:
                    if not isinstance(exit_code, int):
                        exit_code = 0 if exit_code is None else 1
        finally:
            os.chdir(previous_cwd)
            sys.path[:] = previous_sys_path
            sys.argv[:] = previous_sys_argv
            sys.stdin = previous_stdin
            if previous_served is None:
                os.environ.pop(SERVED_ENTRYPOINT_ENV, None)
            else:
                os.environ[SERVED_ENTRYPOINT_ENV] = previous_served

    if help_requested:
        # Uniform with the cold door (`entry_point_shim.run_target`): a help
        # gesture always reports exit_code 0 and never surfaces the target's
        # own parse-error stderr, regardless of what calling it with
        # `["--help"]` actually returned/printed.
        return {
            "stdout": _render_usage_text(entrypoint, stdout_buf.getvalue(), stderr_buf.getvalue()),
            "stderr": "",
            "exit_code": 0,
        }

    return {
        "stdout": stdout_buf.getvalue(),
        "stderr": stderr_buf.getvalue(),
        "exit_code": exit_code,
    }


@register_op("invoke.from_argv")
def _invoke_from_argv(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "invoke.from_argv" handler — dispatch a CLI-shaped argv, in-process.

    Params:
        argv: list[str] — the argv `python -m coordinator_core.invoke` (or,
              with `entrypoint` set, that named CLI) would receive, e.g.
              ["ping"], ["--bare", "coverage.gate", "{}"],
              ["--repo", "<abs-path>", "handoff.list"], ["--dump-op-timeouts"],
              or (entrypoint="cross-repo-memo") ["list"].
        cwd:  str — the CALLING process's cwd (the door's cwd — NEVER this
              server process's own cwd). Threaded through to
              `_dispatch_argv`/`_run_entrypoint`, which use it explicitly for
              repo_root resolution, relative `--repo`/`--params-file` values,
              the `_caller_cwd` telemetry stamp, or (entrypoint set) an
              explicit chdir, precisely so a warm pool worker's own cwd never
              corrupts those.
        entrypoint: Optional[str] — the door image's OWN basename (see this
              module's docstring). ABSENT: unchanged `_dispatch_argv` behaviour.
              PRESENT: names a `coordinator/bin/<entrypoint>.py` CLI whose own
              `main(argv)` runs instead — see `_run_entrypoint`.
        stdin: Optional[str] — the caller's declared stdin payload (door hook
              mode, `COORDINATOR_DOOR_STDIN_MODE=hook`). Becomes the named
              entrypoint's `sys.stdin`; absent reads as empty. Only the
              `entrypoint` leg reads it.

    Returns:
        {"stdout": str, "stderr": str, "exit_code": int} — byte-identical to
        what the resolved CLI, run from `cwd`, would print to stdout/stderr
        and exit with (see this module's own docstring for the one
        deliberate internal-path divergence on the `_dispatch_argv` leg:
        skipping the warm-pipe preamble to avoid dialing this same server
        from inside itself).

    repo_root is unused — this op is "none"-scoped (op_scopes.py): the argv
    it dispatches may itself name a repo-scoped op, but THAT op's repo_root
    is resolved inside the re-entrant `_dispatch_argv` call (or the named
    entrypoint's own CLI) from the explicit `cwd` param above, never from
    this op's own repo_root.

    Raises ValueError — surfaces as a standard JSON-RPC error envelope via
    dispatch_message's handler-exception path, the same as every other op's
    params validation — if `argv` is not a list of strings, `cwd` is not a
    non-empty string, `entrypoint` is present but not a non-empty string, or
    (entrypoint set) the named CLI is not on the committed warm-load
    allowlist or cannot be resolved on disk (see
    `_resolve_entrypoint_script`). It does NOT raise for a failure inside the
    named CLI's own module body or `main` once resolution succeeds — those
    are contained at the op boundary and returned as a nonzero `exit_code`
    (see `_run_entrypoint`).
    """
    argv = params.get("argv")
    cwd = params.get("cwd")
    entrypoint = params.get("entrypoint")
    stdin = params.get("stdin")

    if not isinstance(argv, list) or not all(isinstance(item, str) for item in argv):
        raise ValueError("invoke.from_argv requires params.argv to be a list of strings")
    if not isinstance(cwd, str) or not cwd:
        raise ValueError("invoke.from_argv requires params.cwd to be a non-empty string")
    if entrypoint is not None and (not isinstance(entrypoint, str) or not entrypoint):
        raise ValueError(
            "invoke.from_argv requires params.entrypoint to be a non-empty string when present"
        )

    if stdin is not None and not isinstance(stdin, str):
        raise ValueError("invoke.from_argv requires params.stdin to be a string when present")

    if entrypoint is not None:
        return _run_entrypoint(entrypoint, argv, cwd, stdin or "")

    from coordinator_core.invoke.__main__ import FULL_REPLY_FLAG, _dispatch_argv, _project_refusal_stdout

    dispatch_argv = [a for a in argv if a != FULL_REPLY_FLAG]
    full_reply = len(dispatch_argv) != len(argv)
    stdout, stderr, exit_code = _dispatch_argv(dispatch_argv, cwd, allow_warm=False)
    if stdout and not full_reply:
        stdout = _project_refusal_stdout(stdout, dispatch_argv, cwd)
    return {"stdout": stdout, "stderr": stderr, "exit_code": exit_code}
