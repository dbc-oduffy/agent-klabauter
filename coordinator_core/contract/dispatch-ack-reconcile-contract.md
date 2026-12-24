# Dispatch-ack reconcile contract (key, four states, outcomes, retention, tombstone, wire shape)

> **What this is.** The producer-side interface for `dispatch_ack.AckStore` and the
> `warm.request_status` poll op it serves — what a caller may rely on when a MUTATING dispatch
> comes back `WARM_DISPATCH_INDETERMINATE` (-32004). Cites the 2026-09-09 staff-eng ruling
> (coordinator-content-repo `state/rulings/2026-09-09-staff-eng-rulings-run-c0d7111e.md` § Row M11, read @
> `2860147bc`), which prescribes recording that the engine was asked before it dispatches, and
> stamping the outcome on completion, so the caller's reconcile read cannot false-negative.
>
> **Two corrections to the 2026-09-09 ruling, recorded here because this contract implements it
> against the tree as it actually is, not as the ruling assumed:**
> 1. The JSON-RPC request `id` is **not** unique per dispatch — every caller sends `"id": 1`
>    (`invoke/__main__.py :: _dispatch_argv_body`; both door legs hard-code it too). The key
>    cannot be the request id; it is minted separately (§ 1).
> 2. The frame-read seam the record is admitted at is `coordinator_core/warm/server.py ::
>    _serve_line`, not `coordinator_core/warm/door/`. The door mints a key and carries it into
>    its own -32004, but the admit/stamp/status record lives only in the accept process that
>    `_serve_line` runs in.
>
> Spec backlink: `docs/plans/2026-09-23-warm-dispatch-reconcile.md` (D1-D5, C2).
> Sibling contract: `coordinator_core/contract/completion-evidence-producer-contract.md` — what a
> `finished` state's `outcome` proves about the mutation is that contract's `evidence_class`
> answer, not this one's. This contract makes no claim of its own about mutation correctness.

---

## 1. The key (D1)

There is one minter, `dispatch_ack.mint_key()`, and one clock, `time.monotonic_ns()`. The key is
`f"{pid}-{seq}-{monotonic_ns}"`: the process id, a per-process counter that keeps two mints in one
clock tick distinct, and the mint ns as the last field (`mint_ns_of` reads the last field). The
client calls it once per request and sends the result as the `_dispatch_key` side-channel field
(the same channel already carries `_caller`, `_env` and `_settings_home`). `_serve_line` pops it
before dispatch. The clock is `monotonic_ns()` because it orders across independently-started
interpreters — see `docs/research/spike-verdicts/2026-09-23-dispatch-ack-cost-and-ordering.md`
(viable; Linux picked `monotonic_ns()`; Windows/Darwin readings recorded as owed). The key is never
the JSON-RPC `id`, and the `id` field's current value is unchanged by this contract.

An unkeyed MUTATING frame (the door build mints none; an old client in a rollout skew window
sends none) is keyed by the accept process: `_serve_line` calls the same `dispatch_ack.mint_key()`
before `admit`, so the door path is recorded and its -32004 can name the key. The server-minted key
rides `error.data.dispatch_key` on every MUTATING -32004. A COMPUTE_ONLY unkeyed frame is
dispatched as before and recorded nowhere.

**Invariant: every key's tail, `boot_ns` and `low_water_ns` share one clock.** Eviction lifts
`low_water_ns` to an evicted key's tail (§ 5), and `admit` refuses any key at or below it. A key
minted in another clock domain (wall-clock `time_ns()` is about 1.8e18 against a `monotonic_ns()`
of about 6.5e12) lifts `low_water_ns` past every key a client will ever mint, so every later
client-minted key is refused -32009 until the engine restarts. That was the 2026-10-20
-32009-on-every-call defect, reached after the first eviction of a server-minted key (4000
records). A second minter, or a second clock, reopens it.

## 2. Where the record lives (D2)

`dispatch_ack.AckStore` is an in-memory store in the accept process, guarded by one
`threading.Lock`. It is never disk-backed and never survives process exit by design (§ 5). It
holds three operations a caller-facing reader must understand:

- **`admit(key, method) -> bool`** — "may this frame be dispatched, and is it now recorded as
  asked?" Called by `_serve_line` after every refusal that proves a frame was never dispatched
  (untrusted caller, skew), and before `dispatch(...)`. Refuses (returns falsy / raises) for:
  a key already present in the store in any state — admitted, stamped, or tombstoned (this is
  what makes the `not-dispatched` re-run instruction in § 3 sound); and a key at or below
  `low_water_ns`, or minted before `boot_ns`, even when no tombstone record for it survived
  eviction. Only non-COMPUTE_ONLY methods are admitted, matching `_op_may_mutate`'s fail-closed
  rule. If `admit` raises, the frame is refused as provably undispatched and is never dispatched
  unacknowledged — there is no swallowed-failure path here, unlike `telemetry/op_latency.py`.
- **`stamp(key, outcome, *, error_code=None, result=None)`** — "did the handler return, and
  how?" Called by whichever leg actually sees the handler return (the pool done-callback, or
  the in-process synchronous return). For a `result` outcome, `result` is retained (§ 3a).
- **`wait(key, timeout_secs) -> dict`** — blocks on a `threading.Condition` until the key leaves
  `executing` or `timeout_secs` passes, then answers `status(key)`. It never polls and names no
  settle interval. An unknown or tombstoned key answers at once. The caller bounds
  `timeout_secs`.
- **`status(key) -> dict`** — "what does the engine know of this key?", returning one of the
  four poll states in § 4. Its tombstone insert for an absent, non-evicted key happens in the
  same critical section as its lookup (D3, § 5) — this is what closes the pipe-buffer race.

`boot_ns` answers "could this engine have been the one asked?" `low_water_ns`, the mint time of
the oldest evicted key, answers "could a record for this key have been evicted?" No other value
is carried by the store.

## 3. Stamped outcomes (D2)

Five outcomes are stamped, never more:

| Outcome | Stamped when |
|---|---|
| `result` | The handler returned a JSON-RPC result. |
| `error` | The handler returned a JSON-RPC error (the code travels with the stamp). |
| `abandoned` | `_pool_dispatch`'s timeout branch returned -32004 to the connection before the handler's own return was seen. |
| `worker-lost` | `BrokenProcessPool` — the pool worker died mid-op. |
| `not-dispatched` | Every pre-handler refusal inside `_run_dispatch` or `_pool_dispatch_worker` (including `_settings_home_refusal`), and a successful pre-dispatch `future.cancel()` in `_pool_dispatch`. The handler never ran. |

A -32004 that `_pool_dispatch`'s timeout branch returns to the connection is never itself a
terminal stamp — `abandoned` is stamped later, by the done-callback, once the future actually
resolves. A worker blocked in its handler never resolves its future, because
`_run_joining_handler` joins without a bound, so that stamp may never come; the derived
past-bound answer (§ 4) is what bounds the poll.

Likewise a -32004 from `ipc._dispatch_message_impl`'s op-timeout stamps `abandoned`,
which reads as unknowable-final (§ 4), never as finished.

`_pool_dispatch_worker` runs in a different process and cannot reach the accept process's store
directly; a refusal there marks the worker's own returned envelope with a private side-channel
field (the same rides-the-returned-dict shape `_stderr` already uses). The accept-process
done-callback pops that field and stamps `not-dispatched` from it. **The field never reaches the
wire** — it is consumed before the response is written to the connection.

**Supersede.** `stamp` of `result` or `error` on a record already stamped `abandoned` replaces it:
a late completion outranks the abandonment, and `status` then answers `finished` with the retained
result. Every other re-stamp (any outcome over any stamped record other than that one) is a no-op.

### 3a. Result retention

A `finished/result` stamp may carry the handler's JSON-serialisable `result`. The store keeps the
most recent `RESULT_RETAIN_COUNT = 64` of them, up to `RESULT_RETAIN_BYTES = 4 MiB` in total, in an
LRU separate from the 4000-key state ring. A single result over `RESULT_RETAIN_BYTES // 4` or one
that is not JSON-serialisable is not kept. Evicting a result never changes the key's state: the
key is still `finished`. `status()` then reports `result_digest` and `result_dropped`.

Every `finished/result` stamp also records a bounded **outcome digest** on the key's own record
(the 4000-key state ring, not the LRU): the reply's top-level bool/int/float/null values and strings
up to `RESULT_DIGEST_STR_CHARS = 200`, at most `RESULT_DIGEST_KEYS = 32` of them, with other keys
named under `omitted`; for an `invoke.from_argv` door reply whose `stdout` parses as a JSON object,
that object's top-level scalars sit under `stdout`. A non-dict reply digests to `{"type": <name>}`.
The serialised digest never exceeds `RESULT_DIGEST_BYTES = 2048`, so the digests hold at most
4000 x 2048 B (about 8 MiB) resident. The digest is built without serialising the whole reply, so
a non-serialisable reply still digests. `result_dropped` names why the full reply is gone:
`over-cap`, `not-serialisable`, or `evicted` (LRU count/bytes).

**Pinned until read.** A key stamped `result` or `error` is pinned until `status`/`wait` has returned
it once: the result LRU evicts unpinned results first, so a caller that got -32004 and polls later
still reads the result while the key is within capacity. The pin does not hold against capacity
eviction (§ 5). The engine cannot know which callers timed out, so the pin is "stamped and not yet
read", not an indeterminate mark. The
pinned set is capped at `RESULT_RETAIN_COUNT` in memory, not in reads: past it, or past
`RESULT_RETAIN_BYTES`, the oldest pinned result whose journal entry was written leaves memory
and `status` answers it from the journal (`read_outcome`), so the first unread key still reads
`finished` with its `result`. A pinned key whose journal write failed, or an engine with no
`journal_dir`, keeps its result resident: the result ring's count and byte limits never drop an
unread reply (each is at most `RESULT_RETAIN_BYTES // 4` by `_measure`). `result_dropped: evicted`
is reported only for a result that is neither resident nor journaled.

## 4. Poll states and the outcome → state mapping

The poll answers exactly one of four states, always:

| Poll state | Reached from | What it licenses |
|---|---|---|
| `not_received` | Outcome `not-dispatched`, OR an absent key tombstoned by `status` itself (§ 5) | The **only** state that licenses a re-run: "this key has not run and never will." |
| `executing` | Key admitted, not yet stamped, engine still the one that admitted it, and within `dispatch_ack.OVERDUE_CEILING_FACTOR` times its executing bound (`max(_POOL_RESULT_DEADLINE_SECS, ipc._timeout_for(method))`) measured from admit. Past the bound itself the answer carries `"overdue": true` | No re-run. Wait or poll again. |
| `finished` | Outcome `result` or `error` | No re-run. The outcome and its evidence class (sibling contract, § "What this is" above) describe what happened. |
| `unknowable` | Outcome `abandoned` or `worker-lost`, OR a detectable record-loss case (§ 5), OR an admitted record past its overdue ceiling (reason `abandoned`) | No re-run. The engine cannot say. |

The past-ceiling `unknowable/abandoned` is derived at read time from the record's age and is not a
stamp: the record stays admitted, so a later stamp moves the key to that stamp's state (a late
`result` reads `finished`). A poll that reads it just before `_pool_dispatch` withdraws the
request may later read `not_received`; that only adds a licence, and the reverse order cannot
happen.

Both routes to `not_received` — the tombstoned-absent-key route and the stamped
`not-dispatched` route — exist because `admit` refuses any key already in the store (§ 2); that
refusal is what makes "has not run and never will" a sound claim for either route, not just a
convenient default. A successful pre-dispatch `future.cancel()` therefore stamps
`not-dispatched` and must never surface as `executing`.

## 5. Race safety and the tombstone (D3)

When `status(key)` finds no record for a key that is newer than both `boot_ns` and
`low_water_ns`, it answers `not_received` **and writes a tombstone for that key in the same
critical section as the lookup**. From that point, `admit` refuses any frame later carrying that
key, dispatched or not. This is what turns "the engine never read this frame (yet)" into "the
engine never read this frame and never will" — the property the 2026-09-01 double-execution
incident (row `077d1a9a38b1`) shows is required before `not_received` can license a re-run: a
frame answered `not_received` without a tombstone can still sit unread in a pipe buffer and be
read after the poll, reopening exactly that false negative one layer down.

**Eviction never reopens a tombstoned key.** Eviction is FIFO over the one store and raises
`low_water_ns` to the evicted key's mint time; `admit` refuses any key at or below `low_water_ns`
regardless of whether the tombstone record for it personally survived eviction. A tombstoned key
that later gets evicted is still refused, because `low_water_ns` alone is the refusal condition —
not the tombstone record's continued presence.

**Capacity is a hard bound.** Over capacity the oldest record leaves, whether or not it is pinned,
unread or journaled, so the newest key is never the one evicted and `low_water_ns` follows the mint
times of evicted records only. `warm.request_status` after a -32004 returns the result while the key
is within capacity, and from the journal beyond it; an engine with no `journal_dir` (or a failed
journal write) answers `unknowable(expired)` beyond it, never `not_received`, for a key that carries
a mint time (§ 1). A frame minted at or before an already-evicted key is still refused: the store
cannot tell it from a replay.

**A poll for `warm.request_status` is never itself subject to `admit`'s tombstone or skew
refusal.** `_serve_line` intercepts `warm.request_status` and answers it directly from
`AckStore.status`, before any `admit` call and outside the refusal path that new mutating frames
go through. A poll therefore always resolves to one of the four states in § 4, including during a
skew-driven eviction race — it never itself returns -32004.

## 6. Survival across process exit (D4)

The record deliberately does not survive an engine process exit. Every detectable form of that
loss answers fail-closed, never `not_received`:

- A key minted before this engine's `boot_ns` → `unknowable(engine-restarted)`.
- A key at or below `low_water_ns` (the highest mint time ever evicted) → `unknowable(expired)`.
- The poll reaching the cold handler (no resident engine) → `unknowable(no-resident-engine)`.

Routine engine exits (idle demotion, drain) cannot abandon a pool op in flight — `_serve_line`'s
drain path binds `drain_outstanding() == in_flight() + _pool_outstanding()` before either
shutdown trigger fires — so this path covers crash-only exits. A clock stepping backwards only
ever moves an answer towards `unknowable`, never towards `not_received`.

## 7. Retention (C1 spike figures)

Capacity is a fixed, generous figure — **4000 entries** — rather than derived from the
op-latency sink's dispatch rate: the store is in-memory, each record is on the order of 150-250
bytes, and eviction already fails closed via `low_water_ns` (§ 5). 4000 entries covers at least
10x `ipc.mutation_read_deadline_for`'s longest deadline (`DISPATCH_TIMEOUT_SECS = 30.0s`, so
300s) at a conservatively estimated 10 mutating dispatches/second sustained on one accept
process (`10 * 300 = 3000 <= 4000`). Memory ceiling: ~1MB, negligible against the fleet-floor
24GB host. Full derivation: `docs/research/spike-verdicts/2026-09-23-dispatch-ack-cost-and-ordering.md`.

## 8. New refusal code — tombstoned key

A key `admit` refuses because it is already in the store, or is at/below `low_water_ns`/`boot_ns`
(§ 2, § 5), is reported via a **new** JSON-RPC error code constant distinct from any existing
-32004 shape. This code is intentionally **absent** from `door_core.c ::
is_provably_undispatched` — the door mints a fresh key on every call (§ 1), so a door-originated
frame never meets a tombstoned key, and adding the code there would license a cold re-run the
door has no basis for.

## 9. `warm.request_status` wire shape (D5)

`{"key": str, "wait_secs": number (optional), "expect_engine": {"pid": int, "boot_ns": int} (optional)}` in (`dispatch_key` is accepted as an alias of `key`, matching `error.data.dispatch_key`), COMPUTE_ONLY, scope `none`. `_serve_line`
intercepts and answers it from `AckStore` in the accept process — it is never submitted to the
pool (a pool worker cannot see the accept process's memory and would answer from an empty
store). The intercept matches both the bare `warm.request_status` frame and the door's frame
shape: `invoke.from_argv` with no `entrypoint` and `argv[0] == "warm.request_status"`, whose
`argv[1]` is parsed only as this op's JSON params. `wait_secs` calls `AckStore.wait` on the
connection thread, clamped to `_POOL_RESULT_DEADLINE_SECS`; absent, the answer is immediate. The registered handler itself
runs only on the cold or pool path, where no store is visible: it returns a resident engine's answer
when one can be dialled, else what the journal supports, and `unknowable(no-resident-engine)` when
neither knows the key.

**Dead worker.** No path answers `executing` for a claimed request whose worker process is gone; it
answers `unknowable(worker_dead)` with `worker_alive: false` and `worker_pid`. The store reads the pid
itself when the pool no longer lists it. The journal path reads the pid from the key's claim file,
and also answers `worker_dead` when the intent's engine is gone, no resolution could be recorded and no
live worker holds the claim.
A process is gone when the pid does not exist, is an unreaped zombie, or started after the claim was
written; unreadable liveness counts as alive. A journaled outcome wins over `worker_dead`, and a
`safe_commit` land record keeps its own answer. A claim naming the engine's own pid, an unclaimed
request and a released claim are not dead workers. `worker_dead` is never `finished` or
`not_received`: the worker may have landed its change before it died.

Every answer carries:

| Field | Present when | Meaning |
|---|---|---|
| `state` | always | One of `not_received`, `executing`, `finished`, `unknowable` (§ 4). |
| `reason` | `state == unknowable` | `engine-restarted`, `expired`, `no-resident-engine` (§ 6), `abandoned` (past the overdue ceiling, § 4), or `foreign-engine`: `expect_engine` names another engine and this store holds no record of the key (nothing is tombstoned; `not_received` is never claimed for a key this engine cannot prove it would have admitted), or `worker_dead`: the process that claimed the request is gone (see above). |
| `overdue` | `state == executing`, past the executing bound | `true`. A wait, not a failure; a late `result` or `error` supersedes (§ 3). |
| `outcome` | `state == finished` | `result` or `error`, plus the error code for `error` (§ 3). Names the sibling contract's evidence class for the method; makes no claim of its own about the mutation. |
| `result` | `state == finished`, outcome `result`, and the result was retained (§ 3a) | The handler's original reply. For an `invoke.from_argv` dispatch, a door-form poll replays its `{stdout, stderr, exit_code}`. |
| `result_digest` | `state == finished`, a result was stamped but not kept | The bounded outcome digest (§ 3a): what the op reported, e.g. `committed`, `sha`, `exit_code`. |
| `result_dropped` | with `result_digest` | `over-cap`, `not-serialisable`, or `evicted`: why the full reply is gone (§ 3a). |
| `land_record` | `state` would be `unknowable` and the journal dir holds `<key>.land.json` (`dispatch_ack.record_land_intent`), or a `safe_commit` record is still `executing` | `{"verdict": "committed", "sha"?}` replaces the answer with `finished/result`; `{"verdict": "never-ran"}` replaces it with `not_received/not-dispatched`; `{"verdict": "unresolved"}` leaves the `unknowable` answer and licenses no re-run. A journaled outcome wins over the record. For `safe_commit`, the resolver requires proof that the worker, mutation-capable descendants and outstanding writes have ended. Exact Git attribution then yields `committed` (`finished/result`, `sha`, `retry {eligible: false, reason}`) or `not_committed` (`finished`, no `outcome`). Only an exact command with no prior landings carries `retry {eligible: true, command, gate}`. Unresolved writer liveness or attribution leaves the current state with `inconclusive` and `retry {eligible: false, settles_on}`, with `settles_on` drawn from `worker_end`, `attributable_commit`. `committed_shas` is carried across groups. A definite `committed` or `not_committed` answer is persisted in `<key>.terminal.json` (`dispatch_ack.record_terminal`) with the identity of the land record it came from (phase, sha, base, attempt id, committed shas): a repeated poll or a restarted engine reads the same answer, and a record the worker advanced since no longer matches it. Retry eligibility is never stored; it is rechecked at read time and closes when the record's repo or exact command is gone. The offline reader (`warm.request_status` with no resident engine) answers a `safe_commit` record `inconclusive` with `retry {eligible: false, settles_on: [worker_end, attributable_commit]}`, never `unresolved`. |
| `engine_boot_ns` | always | This engine's `boot_ns`, letting a caller detect a restart it hasn't otherwise noticed. |
| `engine_pid` | always | This engine's pid. |

`expect_engine` comes from the -32004's `error.data.engine_pid`/`engine_boot_ns` (the server's
envelopes carry both; the client's carries `engine_pid` when its breadcrumb read names one) and is
already embedded in the printed reconcile command. The key's `{pid}` field is the minter's pid, so
the key alone never names the engine. A poll with no `expect_engine` answers as before.

## 10. What this contract does not cover

- **What a `finished` outcome proves about the mutation.** That is
  `completion-evidence-producer-contract.md`'s `evidence_class(op)` answer, cited by name, never
  re-derived here.
- **The AckStore implementation, its server wiring, or its tests.** Built in C3 of the spec plan.
- **The `warm.request_status` op's registration, module, or classification entries.** Built in
  C4.
- **Client-side minting, envelope shape, or the CLI poll-command ladder.** Built in C5.
- **The reproduction/acceptance oracle.** Built in C6.
- **The door legs' key-minting and rebuild.** Built in C7; this contract's key format (§ 1) and
  refusal code (§ 8) are what C7 must match.
- **Reading side effects, or naming a settle interval.** The 2026-09-09 ruling rejects both
  outright, and this contract prescribes neither. DR-442 (completion evidence is the engine's
  record, not the side effect) keeps it so: a `finished` stamp is the evidence an op landed, and
  HEAD, `git log` and `git status` are never read back to decide it.
