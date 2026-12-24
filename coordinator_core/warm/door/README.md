# door — the native fast path to the warm engine

## What this is

`door.exe` is a ~5KB native Windows client that replaces the door to the
warm engine, not the engine itself. Measured baseline (per the baton this
was built for, `state/handoffs/2026-08-21_103635_reaching-the-warm-engine.md`):
reaching an already-running warm server costs ~91-128ms of process time on
the operator path, almost all of it a fresh `cmd.exe` plus a fresh Python
interpreter plus client module imports — paid on every invocation, to
relay one line of JSON over a named pipe. A throwaway C spike measured
that exact relay at **2.34ms of process time**, cheaper than `cmd /c
exit`. `door.exe` turns that spike into a shippable artifact.

It does one thing: read `argv[1:]` and the current working directory,
derive the warm server's named-pipe name exactly as
`coordinator_core.warm.election.pipe_name` does, send one JSON-RPC
`invoke.from_argv` request, write back whatever `result.stdout` /
`result.stderr` / `result.exit_code` the server returns. It has no
knowledge of any op's semantics and does not parse the CLI surface — the
server already owns argparse; the door only relays.

**One compiled binary is machine-independent for the fast path.** Pipe
derivation reads its target engine root at runtime from a sidecar file
next to itself (see "Engine root resolution" below), so the SAME
`door.exe` can be copied to any box and pointed at that box's own engine
root with no recompile, no C compiler required there. No root is baked
in: with no sidecar, env override or pointer the door refuses loudly — see
"Correctness: which engine the fallback executes" below.

## The safety property

`door.exe` is a fast path, never the only path. On any doubt whatsoever —
no resolvable engine root, unreadable `_engine_stamp`, pipe not found,
pipe busy, SID lookup failure, short read, malformed response, a response
missing any of `stdout`/`stderr`/`exit_code`, or anything unanticipated
BEFORE the request has been written to the pipe — it falls straight
through to the existing Python entrypoint
(`{engine_root}\coordinator\bin\coordinator-invoke.py`) with the
**original argv, unchanged**, and propagates its exit code. Falling
through is normal operation, not an error, but it is no longer silent:
**every ordinary degrade to cold prints one line to stderr** before
spawning the fallback (see "The fall-through is loud" below). This binary
also emits a diagnostic on its own in the two genuinely fatal cases that
predate that warn: no Python interpreter is reachable at all, or (see "PM
ruling: published engine or nothing" below) no published engine can be
resolved by any means, in which case it refuses outright rather than
spawning anything.

### The fall-through is loud

The original baton for this workstream named the door's prior silence as
the root cause of the whole gap it was built to close: *"The door's
fall-through prints nothing by contract. That is defensible for a fast
path and indefensible as the only signal."* The 13x slow-path gap went
unnoticed for as long as it did because the slow path announced nothing.
So every ordinary fall-through now prints one line to **stderr**,
immediately before spawning the cold entrypoint. The exit code is
untouched — cold succeeds; a warn is not a failure.

**Why stderr, and not the two obvious alternatives.** The door relays the
dispatched CLI's stdout, stderr, and exit code as its own. Stdout is off
the table: a warn there would corrupt a programmatic consumer parsing the
relayed CLI's own stdout as data. Telemetry (`op_latency`) was considered
and rejected, not merely as weaker than stderr but as affirmatively wrong
today: `door_route_signal.py`'s own docstring records that
`op_latency._write_entry` resolves its sink under
`git_common_dir(repo_root)`, derived from `_origin_worktree`/
`_caller_cwd` — and the door protocol carries neither, so a degrade
recorded there lands wherever the EXECUTING process's own cwd happens to
resolve the sink to, not somewhere an operator watching stderr can find
it. Telemetry could only discharge "should not go unnoticed" once the
door carries caller context, which is not in this plan. That leaves
stderr as the only venue that requires no new channel.

**Blast radius, surveyed by class rather than by one grep for forwarder
consumers:**

- `door_route_signal.read_door_route` invokes the door and parses its
  output during install verification. It captures stderr via
  `subprocess.run(..., capture_output=True)` but never asserts it is
  empty and never folds it into stdout — unaffected.
- `coordinator_core/install/tests/test_install_surface_live.py` does not
  invoke the door at all — unaffected.
- Every door-invoking test under `coordinator_core/warm/tests/` and
  `coordinator_core/install/tests/` was checked for a stderr-emptiness or
  stderr-folded-into-stdout assertion; none exists — unaffected.

**Negative spec.** This is not a rate limiter, a suppression flag, or a
"once per session" cleverness. Every degrade prints, unconditionally. If
volume proves to be a real problem in practice, that is a measured
follow-up with its own row, not a hedge built in on day one.

Coverage: `coordinator_core/warm/tests/test_fall_through_warns.py`.

### Correctness: which engine the fallback executes

An earlier revision of this file had the fallback spawn `{python} -m
coordinator_core.invoke` (bare module invocation) specifically so it
would need no resolved engine root at all. **That was a correctness
regression, caught before it shipped and fixed the same day.** Verified
directly: a bare `-m` on this box resolves `coordinator_core` through the
ambient editable-install pin (`sys.meta_path`), which points at the LIVE
working tree — an unstamped, uncommitted, actively-edited checkout DR-315
§2 rules is never an engine. Since the fast-path server is down for real
stretches of time on this box (median server lifetime measured at 5.7
minutes), the fallback is the COMMON path, not a rare corner — every
fallen-through invocation would have silently executed ops out of
whichever tree happened to be `pip install -e`'d, invisibly, since the
output is identical either way.

The fix: `fall_through()` spawns `coordinator-invoke.py` as a SCRIPT PATH,
never a bare module. That script's own `cc_invoke.
require_dispatch_engine_on_path()` call resolves `coordinator_core.
__file__` correctly — verified directly, from inside the spawned child,
with the warm server absent and from a neutral cwd — regardless of the
ambient editable-install pin, because it resolves self-location-first
(`resolve_colocated_agent_klabauter_root`'s own documented contract) rather than
trusting whatever `sys.meta_path` hands it. See "Verification" below for
the exact proof.

`PYTHONPATH`/`AGENT_KLABAUTER_ROOT` env-var overrides do **not** fix a bare `-m`
invocation: the editable-install finder's `sys.meta_path` entry is
consulted before `sys.path` is, so it outranks both. Do not "fix" a
future fallback-path change by reaching for either.

### PM ruling: published engine or nothing

The bar is stronger than "resolve the correct engine when possible" — a
live op must **never** silently execute agent-klabauter (the live tree), full
stop; the published engine, or a loud failure, are the only two
acceptable outcomes. Quoting the ruling directly: *"I'd rather have a
fail than a silent slow ... having a fallback to a 'agent-klabauter' system will
confuse as well as fail, and keeping this loophole makes us blind to the
true state of the engine."* Customers never have a agent-klabauter install at
all, so a degrade-to-agent-klabauter fallback is not a safety net in the field —
it is a local illusion this repo's own dev boxes are uniquely positioned
to produce.

`fall_through()`'s only root is the runtime-resolved one
(`resolve_engine_root()`, sidecar/env), validated (real `_engine_stamp`)
before `fall_through()` ever sees it. No root is baked into the binary: a
machine path baked at build time is meaningless on any other box, so the
baked rung is gone. When the runtime root does NOT resolve or validate,
the door **refuses outright: no process is spawned at all**, a custom
  message naming the remediation goes to stderr, and it exits nonzero.
  This is deliberately not "let `CreateProcessW` spawn Python at a path
  that turns out not to exist and let Python's own generic file-not-found
  error be the failure" — that would still be a nonzero exit, but it
  names no remediation and reads as a confusing error about a
  `agent-klabauter`-shaped path nobody asked for.

Verified directly (see "Verification" below): with no sidecar, no env
override, and no settings-home pointer, the door prints its own clear refusal and exits 1 — no python
process spawned, no partial output, nothing that could be mistaken for a
real op's result.

**Once the request has been fully written to the pipe, the door never
falls through again** — the server may already be executing it, and
re-running a delivered mutation cold can double-execute it (the
2026-08-19 double-commit incident this mirrors: see
`warm.client._try_warm_dispatch_inner`'s own "THE INVARIANT THIS BLOCK
EXISTS TO HOLD" comment). Every post-delivery failure instead prints a
JSON-RPC `-32004` "warm dispatch indeterminate" envelope to stdout and
exits nonzero. The one exception is a JSON-RPC error code
`is_provably_undispatched()` (`door.c`) can prove fired before the server
ever invoked a handler — parse/invalid-request/method-not-found errors,
`ENGINE_SKEW`, and `UNTRUSTED_CALLER_ERROR` — which still falls through
silently, because it demonstrably never ran anything. The door cannot
consult `warm.client._op_may_mutate` itself (it never parses the method
out of its own request), so this is its entire, deliberately conservative
substitute.

### The read is bounded — and its bound is a refusal, not a fall-through

Until 2026-08-21 the door's step 8 was a bare blocking `ReadFile` loop on a
synchronous handle. Against a warm server that ACCEPTS a connection and then
never answers it, `door.exe` blocked **forever** — observed on this box, not
theorised: a resident server sat with zero live `_worker_loop` threads
(accepting and enqueueing, nothing dequeueing), and a batched K=20
process-time run of `door.exe ping` against it produced not one result in
over seven minutes, twice. `warm/client.py` has always given up at 2s; a
door with no deadline at all is strictly worse than the path it replaces,
which is why installing this binary as the operator surface was blocked on
the gap.

**Mechanism: overlapped I/O plus `WaitForSingleObject`** (see the "BOUNDED
PIPE I/O" block in `door.c` for the full argument). The two alternatives
were rejected on the merits, not by default: `SetNamedPipeHandleState`'s
`nCollectDataTimeout` bounds how long a client buffers OUTBOUND bytes for a
REMOTE server and bounds no read on any handle; a timed `PeekNamedPipe` loop
polls, burning CPU under the load norm and adding the ~15.6ms scheduler tick
to every fast-path round trip — twice the door's entire measured 7.8ms
success cost, to guard a failure that almost never fires. Overlapped I/O
costs nothing on the fast path and one blocked, zero-CPU thread on the slow
one.

**Two deadlines, because there are two questions:**

- `DOOR_WRITE_DEADLINE_MS` = **2000**, on the write. Deliberately the same
  number as `client.py :: READ_DEADLINE_SECS`, asked for the same reason
  ("is the server alive enough to take my bytes?"). A frame not fully
  landed within it is one the server's `_parse_frame` cannot dispatch, so
  this expiry is **pre-delivery** and falls through exactly like a refused
  connection. Delivery is judged by BYTE COUNT, never by which branch
  reported it — a write that completed while the cancel was in flight is
  still delivered.
- `DOOR_READ_DEADLINE_MS` = **40000**, on the read. Deliberately *not*
  `READ_DEADLINE_SECS`: that 2s is a liveness probe the Python client can
  afford to abandon because it knows the method and asks `_op_may_mutate`
  whether going cold is safe. This door never parses the method out of its
  own request, so it can never make that call — its only post-delivery move
  is `emit_indeterminate`, which FAILS the invocation. A deadline shorter
  than the server's own budget would manufacture `-32004` refusals for ops
  the server was going to answer. So it is sized as the client's OTHER
  deadline, the mutation arm (`_mutation_deadline_for` →
  `ipc._timeout_for`), whose maximum over every op is the global runaway
  guard `ipc.DISPATCH_TIMEOUT_SECS` (30s; `ceremony.*` clamps below it),
  plus `cc_invoke.py::_op_timeout_ceiling`'s own MARGIN (10s) — the
  identical `max(FLOOR, engine_budget + MARGIN)` = 40s ceiling the COLD
  client already applies to an op whose budget it cannot narrow. Warm and
  cold therefore agree on how long an operator waits before being told
  something is wrong.

The read deadline bounds the DOOR, never the engine — the server does not
stop when it expires — which is exactly why expiry is `emit_indeterminate`
and never a fall-through. Coverage:
`coordinator_core/warm/tests/test_door_read_deadline.py` (cadence-tiered;
stub pipes only, no live warm server).

No retry and no backoff live here. On a no-server miss only
(`ENOENT`/`ECONNREFUSED`, never a full backlog) the door spawns the warm
server detached (`door_maybe_spawn_server`), then runs the cold leg. A
non-hook op's cold child gets `COORDINATOR_WARM_BOOT_WAIT_SECS=0`
(`DOOR_COLD_BOOT_WAIT_SECS`, beside `DOOR_DRAIN_WAIT_MS`) unless the caller
set it, so it answers loudly at once instead of sleeping for the booting
server; so does a non-hook fall-through with no usable service directory.
Hook mode keeps `hook_fall_through`.

## Engine root resolution

Read at runtime, in this order, by `resolve_engine_root()` (`door.c`):

1. **`COORDINATOR_DOOR_ENGINE_ROOT`** environment variable, if set —
   advanced/debug override, documented here rather than treated as part
   of the normal install contract. Must already be
   `Path(...).resolve()`-canonical (see below); the door performs no path
   canonicalisation of its own.
2. **`door.engine-root.txt`**, a sidecar file in the SAME directory as
   the running `door.exe` (located via `GetModuleFileNameW`, never
   `argv[0]` or the process cwd). Exactly one line: the engine root as
   `Path(engine_root).resolve()` produced it — capital drive letter,
   backslash separators, no trailing separator — UTF-8, no BOM. Written
   by `build.py :: write_sidecar()`.

Either way, the result is validated against a real, non-empty
`coordinator_core\_engine_stamp` before use (mirroring
`warm.engine_root.is_engine_root`). Missing, unreadable, empty, or
invalid in either case falls through silently — the same "no doubt
survives" rule as everything else in the safety property, and this
resolution failing does NOT become a second fatal case layered on top of
"no pipe": with no resolved root `fall_through()` refuses loudly and
spawns nothing (see "Correctness: which engine the fallback executes"
above); no root is baked into the binary. The resolved value is used ONLY
to build the fallback's script path; it plays no role in the
pipe-derivation steps above, which already returned their own doubt-free
"give up" verdict before `fall_through()` is ever called.

## Building

```
python coordinator_core/warm/door/build.py <engine_root> [--python <interpreter>] [--compiler clang|cl] [--output <path>]
```

`<engine_root>` must be a **published** engine tree — one carrying
`coordinator_core/_engine_stamp` (see `warm.engine_root.is_engine_root`).
The live working tree (`C:\agent-klabauter`) is never a warm-server host
(DR-315 §2) and `build.py` refuses to build against it.

This does two separate things that happen to share one command:

- **Compiles `door.exe`**, baking neither an engine root nor an
  interpreter: door.c reads `door.engine-root.txt` and `door.python.txt`
  beside the exe (`write_python_sidecar()`; no interpreter sidecar means
  `py -3`). The builder and an install share one rule
  (`pyresolve.door_interpreter`): the pinned interpreter
  (`COORDINATOR_PYTHON`, then `coordinator.python`), else the running one, so
  `door.python.txt` records the pin, or the running interpreter when no usable
  pin is set. `--python` overrides it.
- **Writes the sidecar** (`write_sidecar()`) next to the compiled binary,
  resolving `engine_root` once, in Python, so the clone-hash input the
  door's pipe-name derivation uses is byte-identical to what
  `election.pipe_name` computes — no C-side path-canonicalisation code
  exists anywhere to drift out of sync with `Path.resolve()`. This is the
  ONLY engine-root source.

To ship the SAME compiled `door.exe` to a different box (or point it at a
different engine root without recompiling), copy the binary and call
`write_sidecar()` again there — no compiler needed on that box. The door
then targets the NEW root immediately; a box with no sidecar refuses
loudly.

### Reproducibility and provenance — `door.exe` is committed, and verifiable

The compiled binary is committed to the repo (no install box can be
assumed to have a C compiler — see "Install-chain wiring" below). Trust
in that binary is not taken on faith; the PM's own ruling on this: *"rebuild
it yourself and see it work; here is the source hash it came from"* —
explicitly **not** bit-for-bit determinism across different compilers or
toolchains, which is out of scope.

Every build writes `door.exe.provenance.json` next to the binary — the
SHA-256 of every source it was built from, plus the compiler and its
version:

```json
{
  "door_c_sha256": "...",
  "sources": {
    "door.c": "...",
    "door_core.c": "...",
    "door_core.h": "..."
  },
  "compiler": "clang",
  "compiler_version": "clang version 22.1.2 (...)",
  "built_at": "2026-08-21T11:49:29+00:00"
}
```

**`door.c` is no longer the only source.** Since the shared core was split
out, `door.exe` is compiled from `door.c` *and* `door_core.c` (the
OS-agnostic half — SHA-1, the buffer, the envelope reader, and
`is_provably_undispatched()` — shared verbatim with the POSIX door). So
`sources` is the complete answer to "what produced this binary", and it is
the field to check.

`door_c_sha256` is retained **unchanged**: still exactly `sha256(door.c)`,
so existing comparisons against a clone's `door.c` keep working. But a
verifier who checks only that legacy field would now miss a change to the
shared core — which is precisely the safety classification. Check
`sources`.

`engine_root` is never recorded: it is not a build input to the image, and
a machine path has no place in a published record.

A mismatch between a recorded hash and the current source is detectable
with one `sha256sum`, by anyone, without a compiler.

**Two commands** to actually rebuild and verify, same compiler AND the
same engine tree as the committed binary was built with (`<engine_root>`
feeds only the published-engine check, the sidecar and the stamp, never the
image):

```
python coordinator_core/warm/door/build.py <engine_root>              # rebuild in place
python coordinator_core/warm/door/build.py <engine_root> --verify     # rebuild to a temp path, hash-compare, exit nonzero on mismatch
```

`--verify` works because `_compile()` passes `/Brepro` to the linker
(clang → lld-link, or cl → link.exe — both understand the same flag),
which replaces the PE header's embedded build timestamp with a
content-derived value. Verified directly (2026-08-21): without this flag,
two back-to-back builds from byte-identical `door.c` differed in SHA-256;
with it, they match exactly.

**What a MATCH does and does not prove.** The image carries no engine
root, so the same source and compiler give the same bytes whatever
`<engine_root>` is passed. So:

- **MATCH** proves: this exact source, compiled by this exact
  compiler+version, produces the exact bytes of the committed `door.exe`.
  It is a claim about *reproducibility of the build*.
- **MATCH does NOT prove**: that the binary is correct for the box running
  the verification; the runtime sidecar decides which engine it reaches.
- **MISMATCH** is the actionable signal: either the source or the binary
  drifted from each other, or the compiler differs from
  `door.exe.provenance.json`'s recorded version.

**Running `--verify` from a PUBLISHED MIRROR clone (e.g.
`C:\agent-klabauter`) is safe, but a manual `sha256sum door.c` there is
NOT — these are two different checks with two different answers, and
conflating them reads as tampering that isn't there.** Percolate's
publish content transform rewrites every `agent-klabauter`-shaped identifier
(function names, env-var names) when this repo's files are synced to a
mirror — confirmed directly (2026-08-21) against the mirror's own
`cc_invoke.py`: the live tree's `resolve_colocated_agent_klabauter_root` ships
there as `resolve_colocated_agent_klabauter_root`. `door.c` mentions
`agent-klabauter`/`AGENT_KLABAUTER_ROOT` six times, but ONLY in comments — grepped and
confirmed, none of the six touch an actual C identifier, macro, or
string literal the compiler reads. Proved this doesn't matter to
`--verify` empirically, not by assumption: built a copy of `door.c` with
the same token rewrite pattern applied (`agent-klabauter` → `agent_klabauter`,
`AGENT_KLABAUTER_ROOT` → `AGENT_KLABAUTER_ROOT`) and compiled it — the resulting
binary was **byte-identical** to the committed `door.exe`, because
`/Brepro` aside, comments never reach codegen. So a mirror-side
`build.py --verify` (which rebuilds and hash-compares the COMPILED
bytes, never the source text) still correctly reports MATCH. What does
NOT survive the trip is `door.exe.provenance.json`'s recorded source
hashes — `door_c_sha256` and the `sources` entries — which hash the live
tree's SOURCE TEXT including those six comment lines; a mirror-side
`door.c` will legitimately hash differently there, and that is expected,
not a sign anything is wrong. Trust `--verify`'s own compiled-byte comparison over a manual
source hash on a mirror clone. This is current-state, not a guarantee:
if a future edit ever puts a `agent-klabauter`-shaped token into actual code
(rather than a comment), this safety would need re-proving, not assumed
to still hold.

`coordinator_core/install/door_install.py :: rebuild_and_verify_prebuilt()`
is the same check, re-exported for callers already in that module.
Neither runs automatically on every install (that would reintroduce a
compiler dependency the runtime-sidecar design exists to avoid) — both
are CI/audit-time checks.

### In-repo staleness — resolved, not gravestoned (2026-08-27)

A workstream baton once flagged this directory's committed `door.exe` as
stale against `door.c` (19:56 vs 16:32 on 2026-08-21/22) and separately
claimed `door.engine-root.txt` was missing. Checked directly against this
repo: `door.engine-root.txt` **is** present and correctly `.gitignore`d
(`.gitignore:204`) — it is a per-box sidecar (`write_sidecar()`'s output),
never meant to be committed, so its absence from `git status` is not a
gap. `door.exe` and `door.exe.provenance.json`, by contrast, are NOT
gitignored — they are tracked, committed build artifacts, and a sibling
chunk (C0c) has since rebuilt both from the post-C0, post-C4b source, so
the staleness this row was dispatched to resolve no longer exists as of
this check. Verified by `build.py --verify`, which reports MATCH — the
committed image reproduces byte-for-byte from the committed source. That
check, not a timestamp comparison, is the one worth repeating: the build
is deterministic (two rebuilds hash identically), so a MISMATCH is always
real staleness rather than toolchain noise.

The three files did NOT land in one commit, and the log will mislead a
reader who assumes they did. `door.c` landed in `e4a324ff9` (wave 1);
`door.exe` and `door.exe.provenance.json` landed in `f03a0459c` — a peer
session's unscoped "docs maintenance" commit that swept this session's
uncommitted working tree. See
`state/lessons/2026-08-27-an-unscoped-peer-commit-swallows-uncommitted-working-tree-work.yaml`.

That leaves the narrower question this row actually owns: does the
in-repo committed copy serve any purpose the installed door does not?
**Yes — it is not a dev convenience, it is the install chain's only
source.** `coordinator_core/install/door_install.py :: install_door()`
`shutil.copy2`s `_PREBUILT_DOOR_EXE` (this directory's `door.exe`) to the
target box, precisely because "Reproducibility and provenance" above
already establishes no install box can be assumed to have a C compiler.
Deleting the in-repo binary would break every install that isn't also a
build. **Determination: no gravestone — keep the committed binary,
verified current as of this check.** If a future check finds it stale
again, that rebuild is its own row (`door.exe` +
`door.exe.provenance.json` in `writes:`), never folded into a
decision-only pass.

The engine *token* (`coordinator_core/_engine_stamp`'s content hash) is
**not** cached anywhere, baked or sidecar — it rotates every publish
round, so `door.exe` re-reads and re-hashes the stamp file on every
invocation, matching `warm.client.engine_token()`'s own per-dispatch
recomputation.

`build.py` prefers `clang` (present on this box at
`C:\Program Files\LLVM\bin\clang.exe`), falls back to `cl.exe`, and exits
with a plain message naming what it wants if neither is on `PATH`.

## Protocol

One line of newline-terminated UTF-8 JSON out, one line back — see the
module docstring at the top of `door.c` and the fixed shape in the
dispatching baton. The door never adds a process to the warm path: exactly
one process (`door.exe` itself) runs when the fast path succeeds.

## Verification (2026-08-21, session 1c9c881e)

Built against `C:\agent-klabauter` (the published mirror — the only warm
host, per DR-315 §2). Derived pipe name compared directly against Python's
own computation on that clone, both before and after the runtime-sidecar
revision — byte-identical in every run, engine token differing only when
a publish round actually landed between readings (expected; the door
recomputes it live and needs no rebuild for that).

`door.exe ping` against the live warm server connects, derives the
correct pipe name, and sends a correctly-shaped `invoke.from_argv`
request. As of this writing the server still replies `Method not found:
'invoke.from_argv'` (that op is a sibling deliverable in this same
dispatch and has not been published to the mirror yet) — a
provably-pre-dispatch error, so the door correctly falls through silently
and produces the expected `ping` output via the Python fallback. This
exercises the entire pipeline — SID derivation, stamp read, token hash,
clone hash, pipe connect, request framing, response parsing, fallback —
except the true fast-path success reply, which needs `invoke.from_argv`
live to exercise.

The post-delivery refusal (never re-execute a delivered request) was
proven against a hand-built fake pipe server that accepts the write and
then closes without answering: the door printed the `-32004` envelope and
exited nonzero, with no fallback process spawned. The env-var override
and a missing-sidecar fallback were both verified directly. A
use-after-free in the pre-delivery fallback path (freeing `wargv` before
`fall_through` read it) was found and fixed during this same
verification — see the run-report sidecar for the reproduction.

**Process time**, measured with the job-object instrument
(`coordinator_core/benchmarks/process_time.py`, batched K=20) against a
server this session booted and tore down in isolation (hardlinked clone,
distinct pipe hash — never the real fleet klabauter server, which was
down for an unrelated reason at measurement time):

| what | process time |
|---|---|
| bare no-op exe (process-creation floor) | 2.3ms |
| `door.exe` resolving the engine root and stopping | 4.7ms |
| `door.exe` full warm round trip (`ping`, real server) | 7.8ms |

Well inside the PM's ~60ms bar and the standing gate's 200ms ceiling
(`coordinator_core/benchmarks/tests/test_warm_door_process_time_gate.py`).

**Fallback engine correctness** (2026-08-21, same session, after the
above): proven with a temporary, opt-in debug print of the constructed
fallback command line (added, exercised, then removed — never shipped),
combined with a one-line, throwaway-only patch to an ISOLATED copy of
`coordinator-invoke.py` (a hardlinked/copied clone beside
`C:\agent-klabauter`, never the real published mirror or the live tree)
printing `coordinator_core.__file__` from inside the spawned child. Run
from a neutral cwd, with no warm server started for that isolated clone
at all (forcing the fallback deterministically, without touching the real
fleet server):

```
DOOR_DEBUG_CMDLINE (temporary): <python.exe> <isolated-root>\coordinator\bin\coordinator-invoke.py ping
PROBE coordinator_core.__file__: C:\agent-klabauter\coordinator_core\__init__.py
```

The probe resolved to the REAL published mirror, not the isolated clone
itself (that clone lacked a `pyproject.toml` self-location marker, so
`require_dispatch_engine_on_path()`'s ladder fell through to its own
registry rung) and, critically, **never** to the live working tree —
confirming the fix holds via either resolution rung. Re-verified argv
fidelity (a tricky op-name argument round-tripped exactly through the
restored `coordinator-invoke.py` fallback), the missing-sidecar case
(at the time, fell back to a baked root; that rung is since removed and the door now refuses loudly), and the post-delivery refusal (unaffected by
this fix, re-confirmed against the same fake-pipe-server harness).

## Install-chain wiring

`coordinator_core/install/door_install.py` installs this as
`coordinator-invoke.exe` — see that module's own docstring for the full
precedence findings (PATHEXT, no `.ps1` shadow, why settings-home `bin/`
beats the pip console-script entrypoint by PATH order) and why it is a
dedicated step rather than folded into `substrate.py`'s generic
`coordinator/bin/` scan. Built and verified against a scratch directory
only — wiring the real call into the live install flow (pointing it at
the actual settings-home) is a deliberately separate, deferred decision.

## `--when-applies`: start a production-only hook script only when its payload could apply

```
hook-run --stdin-hook --when-applies=<leg>[,<leg>] -- <command> [args]
```

`door.c` reads the payload (up to `DOOR_STDIN_MAX_BYTES`), asks `door_when_applies`, and either exits 0 with
empty stdout or starts the command (`CreateProcessW`, `CREATE_NO_WINDOW`, each argument through
`quote_arg_w`) with the original stdin bytes; stdout, stderr and the exit code come back unchanged. It runs
before engine-root resolution and never dials the pipe. Any doubt, including a legs argument that will not
convert to UTF-8, starts the command. No `--` or no command: one stderr line, exit 1 (never 2). A command
that cannot start gets the "guard did not run" answer, exit 0. A `DOOR_PRIVATE_REQUIRED` build refuses the
mode through `private_not_delivered`. Same contract as `README-posix.md`; `tests/test_when_applies.py` runs
against the rebuilt image.

A leg written `@<path>` names the caller's own conditions file (format:
`docs/reference/plugin-hooks-through-the-engine.md`), answered by `door_when_applies_with` with `door.c`'s
`door_files_t` callbacks; pinned by `tests/test_when_applies_conditions.py`.

The `python-launch` probe rules out a command that only mentions python and `.py`: it cuts at every `;`,
newline, `|`, `&`, `(`, `)` and backtick regardless of quoting and starts the command when any piece's first word
could launch python (an interpreter, a wrapper or nested shell, an assignment, `$` or `%`, a non-ASCII name,
or an unclosed quote).

A `file_path` rule is matched on every OS both as sent and with `\` read as `/`, repeated `/` collapsed and `/./`
reduced to `/`. The `external-workspace` probe rules a write out only when no folder of its `file_path` is named
like a registered external workspace root (spelled or resolved) in the settings home's `machine-local/`
registry files; a registry it cannot read for certain starts the command.

## `coordinator-invoke --wait`: one process for a whole wait

```
coordinator-invoke --wait CONDITION... [--for SECONDS]
```

It takes the place of a shell loop, which starts new processes every round. `door_wait` (`door_core.c`) checks the
conditions every half second in the one process and never asks the engine, so it also works while the engine is
stopped. Without `--for` the limit is 600 seconds; the most is 86400.

| Condition | Holds when |
|---|---|
| `--file PATH` | the file or folder is there |
| `--file PATH --contains TEXT` | the file holds the text (at most 4096 bytes); one left from an earlier run counts too |
| `--file PATH --lines N` | the file has at least N whole lines |
| `--gone PATH` | the path is certainly not there; one that cannot be looked at does not count |
| `--pid N` | the process has ended |

With several conditions (at most 16) the first that holds ends the wait and is named.

| Exit | Meaning |
|---|---|
| 0 | a condition held |
| 1 | time over |
| 2 | wrong arguments, nothing was waited for |
| 3 | a `--pid` that was not running at the start, or cannot be watched |

On Windows, `--pid` takes the Windows process id. Git Bash's `$!` is another number; `/proc/$!/winpid` holds the right one.
Only the name `coordinator-invoke` takes `--wait`. Pinned by `tests/test_wait_command.py`.

## `hook-run --serve`: one process, many hook calls

`hook-run --serve` keeps running and answers one hook call per line on stdin. A call that the running engine answers
starts no process. The mode is recognised only when the image is named `hook-run` and `--serve` is its only argument. A
required-private build refuses it. One-shot use is unchanged.

Each request runs the same code as a one-shot call, on its own thread, with its own environment, directory, stdin and
output. Up to 32 run at once; one more is dropped at once.

**Request**: one JSON object per line, UTF-8.

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | Number or string. Copied to the answer exactly as written. **It must be unique among the requests in flight**: serve does not check, and two answers with one id cannot be told apart. |
| `args` | yes | Array of strings: what would follow `hook-run` on a command line. |
| `stdin` | no | String: the bytes the one-shot call would read. Absent means empty. |
| `env` | no | Object of strings: the request's **whole** environment, never merged. Absent means the environment serve was started with. |
| `cwd` | no | Absolute path of an existing directory. Absent means the directory serve was started in. |

**Answer**: `{"id":<id>,"code":<int>,"out":"<text>","err":"<text>"}` on one line, in completion order. `code` is a signed
32-bit number: a child that ends with 0xC0000005 reads as -1073741819. A byte of output that is not valid UTF-8 becomes
U+FFFD.

When `out` or `err` is not valid UTF-8, the answer also carries `out_b64` or `err_b64`: that stream's exact bytes in
base64. Both fields are optional. A caller that needs exact bytes reads them first and falls back to the text field.

### No answer line means: run the one-shot launcher

**A request without an answer line has no verdict. It never means "allowed".** The caller must then run the one-shot
launcher for the same call. It falls back at the first of these:

- the line `hook-run --serve: dropped <id>: <reason>` on serve's stderr (`-` when no id could be read);
- serve exits before the answer;
- the caller's own deadline.

Serve drops a request:

- whose line is not a valid request (bad JSON, a wrong type, a missing field, a NUL in a string, an environment name
  Windows does not take), is over the size cap or has no end;
- whose `cwd` is not an absolute existing directory, or whose command line is over the Windows limit;
- that arrives while 32 are in flight, or after serve's own image was renamed or replaced;
- whose guard or command could not be started, for example because its directory has gone since;
- that ran out of memory, pipes or threads. From that moment it writes nothing, sends nothing and starts nothing;
- that crashed, or was still running 75 seconds after the end of the input.

In the last three cases the engine or a command may already have acted, so the fallback can repeat a submission.

An engine that is stopped, slow or restarting does not lead to a drop. The request then gets the answer the one-shot
launcher gives in that state, guard refusals included.

### When serve exits

| Code | When |
|---|---|
| 0 | stdin closed. Requests in flight get up to 75 seconds; then serve ends their child processes and drops them. |
| 0 | Its own exe path is missing or names another file. Checked once a second and before each request. Serve then runs no new request and drops each one that still arrives. It waits for what is in flight, until stdin closes and the 75 seconds are over. |
| 1 | A request crashed: at once, without the other answers. |
| 1 | An answer could not be written to stdout. |

Never send a submission through serve if you repeat after exit 1. A crash also loses the answers that other requests had
ready, including that of a submission the engine already holds.

After an exit with 1 a child process that was running, such as a cold guard, is left to finish on its own. No job object
ends it: an engine that the child starts would end with it.

A fault that never reaches the handler (heap corruption, stack overflow) ends serve at once.

### What differs from one-shot

- **No caller pid on a submission.** `_caller` carries no `pid` when the op or the payload is an engine-ask or bug-blitz
  submission. The engine lets a detached emit continue only when that process has exited, and serve does not exit.
- **Serve is never the engine's parent.** Claude Code ends serve's whole process tree, and an engine in it would end too.
  `CREATE_BREAKAWAY_FROM_JOB` does not prevent that. So serve starts its own image as
  `hook-run --serve-start-detached server` (or `restart`); that process starts the engine, or
  `warm-engine-stop.py --restart`, under the engine root it resolves itself, and exits at once. It takes no command:
  anything but those two words ends with 2 and starts nothing. If it cannot be started, no engine is: serve never starts
  one directly.
- **A call that ran out of time does nothing more.** One-shot ends its process with the answer. In serve the thread runs
  on, so its next output, file change, engine write or child start ends it instead.
- **A grandchild that keeps a child's output open** is not waited for once the child has exited.

Per-request state is `door_call_t`. Calls that touch process-wide state go through the wrapper block near the top of
`door.c`; `tests/test_door_call_context.py` fails when one goes around it.
