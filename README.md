# agent-klabauter

**agent-klabauter is the control-plane engine for a fleet of repositories whose engineering work is
executed by AI agents.** It exists to answer one question: can agentic software engineering be
run at scale — token-efficiently, to a consistent standard, and leaving a record that a human can
read and a machine can query — without the whole thing resting on a model remembering its way
there?

The lever is moving coordination out of prose and into computed artifacts. A rule written in
prose has to be noticed, retained, and applied every session. The same rule written as an
operation fires whether or not anyone remembered it, costs nothing to re-read, and emits a fact.

<!-- mirror-parity:divergent-start -->
The name is the *Klabautermann*, the kobold of North Sea and Baltic sailors' folklore, who lives
below decks and keeps the ship sound without ever being seen doing it.
<!-- mirror-parity:divergent-end -->

---

## How agent-klabauter fits with the coordinator plugin

Two repositories make one system, with an optional third.

- **The plugin** — the doctrine and the agent-facing surface: the rules, skills and slash
  commands, the session ceremonies, and the meaning of every artifact shape. This is what an agent
  experiences. <!-- mirror-parity:divergent-start -->It is
  [agent-coordinator](https://github.com/dbc-oduffy/agent-coordinator), the counterpart to this repo.<!-- mirror-parity:divergent-end -->
- **agent-klabauter** (this repo) — the engine underneath it. It produces and mutates the authoritative
  on-disk work-state, triggers sessions, and computes the answers the doctrine would otherwise
  have to ask someone to remember. It owns mechanism, not meaning.
- **A retrieval layer** (optional, not yet released) — indexing and query: chunker, embedder,
  query surface. It reads agent-klabauter's artifacts; agent-klabauter never writes into its store.

The dependency runs both ways. The plugin's mutating operations fail without the engine, and the
engine's installer leaves out what it takes from the plugin when that is missing, and says so.

The split is deliberate. A harness config directory is a guarded surface, and executing code
accumulating inside an agent's own instruction directory trips vendor safety guards. A separate,
versioned program avoids that, and lets an engine change ship without a doctrine change and vice
versa.

---

## The problems it solves

**1. Prose doctrine is squishy, and it is not free.**
An instruction reaches an agent by harness mandate (config files read on boot), invocation
(skills, slash commands), injection (hooks), or the prompt itself. Only the prompt is under a
human's control at the moment it matters; the rest is prose the model must notice and choose to
apply, and most of it is read on boot whether or not it is used.

The governing test is: *for every rule, what artifact discharges it?* "The operator remembers"
is not an answer, and neither is a checklist that emits commands for someone to run by hand. So
rules become ops that compute the result and apply it: review gates, schema-drift gates, plan
task-spine mutation, changelog and release-tag ops. The standing design rule is *ergonomics over
enforcement* — make the correct path the cheap one, and reserve hard blocks for irreversible harm.

**2. Judgment that can't be automated can still be governed.**
A fresh ask is *sized* before it is acted on, and the size picks the room: dispatch it, shape it,
plan it, or route it into a roadmap. Plans pass review before execution, execution is delegated,
and results are reviewed again on the way out. The model still decides; it just cannot skip a
stage, because the stage is a gate in the artifact rather than a sentence in a document.

**3. Work should leave its own record, without anyone stopping to write one.**
Commits get human-legible, machine-parseable context injected — which session, which plan, and
*why*. Invoking the plan skill mints a schema-conformant plan skeleton. Plans, handoffs and
roadmaps carry durable IDs that flow into one another, and blocking is computed: verified
completion of plan X flips plan Y out of blocked by itself.

In-flight work is a durable, typed record (a handoff, or baton) with real lineage. Ops walk that
graph and answer questions no human reliably asks — *did this baton's parent ship without it? has
this plan been reviewed but never picked up? is this memo actionable, aging, and owned by
nobody?* A session that hits its context limit mid-task loses nothing important, because the
record was already on disk.

**4. Shell on the hot path is not portable.**
Agent tooling is trained to reach for bash, which on Windows means a cold `bash.exe` per
invocation on the commit path, or a silent no-op where no bash exists. The engine is one native
program for Linux, macOS and Windows, and it starts no shell of its own on that path.

---

## What it is

One native program, `agent-klabauter`, with several hundred operations and commands:
`agent-klabauter <op> '<json>'`, and `agent-klabauter --list` names them all. Nothing needs to be
running first, and each operation has a time limit.

A **server** of the engine starts with the first call of the installed program and answers calls faster. It goes a
day after the last one; `COORDINATOR_WARM=0` keeps it from starting, and every call works without it.

| Family | What it covers |
|---|---|
| `handoff.*`, `baton.*` | In-flight work lifecycle, lineage walks, reconciliation on ship |
| `fleet.*`, `session.*` | Cross-repo state, session ledger, attribution |
| `ceremony.*`, `workday.*` | Session-ceremony machinery (start, complete, weekly close) |
| `memo.*` | Cross-repo memo channel — the fleet's inter-repo message bus |
| `sizing.*`, `plan.*`, `goal.*`, `roadmap.*` | Ask sizing, plan task-spines, goal records, initiative DAG assembly |
| `review.*`, `ci.*` | Review gates, security/audit sweeps |
| `cartography.*` | Structural symbol/edge mapping, fallback when no semantic index exists |
| `release.*` | Tags and releases |

---

## The path a piece of work takes

Every stage is an artifact that the plugin's doctrine reads and advances:

1. **An ask arrives** and is sized; sizing picks the room (dispatch, shape, plan, or roadmap).
2. **A plan is reviewed** before it may be executed; execution is a named gate.
3. **Delegates execute** against the reviewed plan, in parallel where scopes are disjoint.
4. **Results are reviewed again**, and the plan, its handoff lineage, and any roadmap it belongs
   to are reconciled from what actually landed.

---

## A software factory, across model families

An ask goes in and the engine sizes it, plans it, reviews the plan, executes it through
delegates and reviews the result before it lands. That is a software factory built from
artifacts and gates, not from one model's memory of the process.

The factory is not tied to one vendor. Six agent hosts work alike: **Claude Code**, the home of the
plugin's doctrine, **Codex**, **Grok** (Grok Build), **Agy** (Antigravity), **Muse** and **Vibe**.

They also talk to one another. A Claude session addresses a peer with SendMessage, and where the
host supports messages between sessions natively, that is the route. Elsewhere the engine carries
them, and between machines it moves them over ssh and does nothing else there.

---

## Release channels

- **`main`** — the release channel. Install from this.
- **`candidate`** — public, and our nightly: the makers run it themselves for dogfooding before
  changes reach `main`. Open to anyone to track; most users should stay on `main`.

A plain clone lands on `main`, and `INSTALL.md` and `AGENTS.md` install from it.

## Install

You need git, one of the six agent hosts, and the counterpart,
[agent-coordinator](https://github.com/dbc-oduffy/agent-coordinator); no interpreter and no package manager. There are programs for
Linux x64, macOS on Apple silicon and Windows x64.

[`INSTALL.md`](INSTALL.md) has the steps. **Read there first what `install` changes on your machine:** among other things,
it changes settings of git and of your shell, and what you type to an agent is saved in the repository.

---

## Status

In production use across the originating fleet.

---

## Licence

Apache-2.0 with a Commons Clause rider — **source-available, not OSI-approved.** The rider bars
resale of the software itself; it does not restrict internal use, modification, or redistribution
of derivative works. [`LICENSE`](LICENSE) is authoritative over this summary.

Using the engine at work, on commercial work, is covered by the standard grant and needs no
permission. If your organisation bars non-OSI licences, [`COMMERCIAL.md`](COMMERCIAL.md) describes
a free written internal-use grant, issued on request.

---

## Reading further

- [`docs/reference/`](docs/reference/) — who owns which data, and how the parts fit together.
- [`AGENTS.md`](AGENTS.md) — entry point for an AI agent asked to install this.
- [`CONTRIBUTING.md`](CONTRIBUTING.md) — how patches land, and how this repository is published.
- [`NOTICE.md`](NOTICE.md), [`SECURITY.md`](SECURITY.md), [`PRIVACY.md`](PRIVACY.md),
  [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) — licensing and policy.
