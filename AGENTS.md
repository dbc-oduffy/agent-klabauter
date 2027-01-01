# agent-klabauter — Agent Entry Point

> **You are an AI agent reading this file.** Someone pointed you at this repository. Read this before you improvise.

## What this is

One program, `agent-klabauter`: a control-plane engine that turns coordination rules into operations that compute their
answer. Nothing needs to be running before a call.

It is the engine that [agent-coordinator](https://github.com/dbc-oduffy/agent-coordinator) requires. If you were sent here
by that install, this is one step of it: finish here, then go back.

## Install

Read [`INSTALL.md`](INSTALL.md) and follow it. **First show the person its section "Before you install: what it changes and deletes"**, and tell them that what they type
is saved in `.coordinator-local/` of the repository, which git does not ignore.
Ask whether sessions may start without asking for permission, and pass the answer on as `--handbrake yes` or `no`. Never answer
it for them.

In short, with the program of your system from `coordinator_core/native/`:

```
<program> install --check --content <folder of agent-coordinator>
<program> install --content <folder of agent-coordinator> --handbrake <yes or no>
```

**Install from `main`, unless whoever sent you named `candidate`.** A clone without a branch argument is on `main`.

## Verify

Do not report success before both end with status 0, in a new terminal:

```
Agent-klabauter install --check
Agent-klabauter doctor
```

`doctor` names what is wrong and what mends it. Do that; do not guess.

## Use

```
Agent-klabauter <op> '<json>'
Agent-klabauter <command> [args]
Agent-klabauter --list
```

`--list` has every operation and command. Read it rather than guessing a name.

## What you must NOT do

- **Do not copy the program somewhere by hand and call that an install.** Hosts, git and the settings would not know it.
- **Do not start its server by hand or debug a connection to it.** A session starts it; a call without it always works.
- **Do not wrap it in a shell script.** Windows is first-class, and there may be no shell.

## Licence

Apache-2.0 with a Commons Clause rider: **source-available, not OSI-approved.** If the person you work for needs an answer
about the licence, read `LICENSE` and `COMMERCIAL.md` and quote them.
