# Privacy Policy

**agent-klabauter** — a control-plane engine by [Dónal
O'Duffy](https://github.com/dbc-oduffy)

Last updated: 2026-12-25

## What this software does

`coordinator_core` computes and mutates coordination state — handoffs, plans, reviews,
session records, changelogs — as files inside your own repositories. It runs on your machine,
invoked by you, by a git hook, or by an agent session you started. A resident server may stay
during sessions; it listens on this machine only.

## Data collection

This software does **not** collect user data and sends none to its makers or to anybody else: no analytics, no
telemetry, no crash reports. What it counts about its own work stays in files on your disk.

## What it connects to by itself

- **Its own updates.** While its resident server runs, the engine fetches its own clone with `git`, at most every ten
  minutes, from the remote that the clone has: normally this repository on GitHub. If there is a newer release on the
  branch that it follows, it moves to it. GitHub sees what it sees of any `git fetch`: your address and, if you use one,
  your login. `python3 -m coordinator_core.warm.engine_roll --hold "<reason>"` stops this, and the same with
  `--release-hold` lets it go on. With `COORDINATOR_WARM=0` there is no resident server and so no such fetch.
- **What is left of your subscriptions.** Every 20 minutes the installed program `subscription-allowance` asks the
  command-line tools of the agent vendors that you are signed in to how much of your allowance is left. They ask their
  own services, with your own login. No model runs for it. Remove its scheduled job to stop it.
- **Pushes, on a machine set up to develop the engine or the plugin.** There, commits on your own working branches are
  pushed to the remote of their repository without being asked. On every other machine they are not. `push-hold set`
  stops all pushes of a repository.

## What it sends because you asked

Commands that push, send a memo to another repository, open a pull request or talk to another of your machines do so
over your own `git`, `gh` and `ssh`, with your own logins.

## Where your data goes

Everything the engine writes is on your own disk:

- **Work-state artifacts** — in your project's own working tree. If you commit and push them, they go where you push.
- **Machine-local settings and logs** — in a settings directory in your home directory.

There is no hosted component of ours to send anything to.

## Third-party services

The engine brings none of its own. It uses those that you already have: your `git` remotes, and the agent tools that you
start with it. Your relationship with Anthropic, OpenAI or any other vendor stays as it is.

## Source code

This repository is **source-available** (Apache 2.0 with a Commons Clause rider — see
`LICENSE`). Every claim above is auditable: read the code at
[github.com/dbc-oduffy/agent-klabauter](https://github.com/dbc-oduffy/agent-klabauter).

## Contact

Questions about this policy: open an issue on the [GitHub
repository](https://github.com/dbc-oduffy/agent-klabauter/issues).
