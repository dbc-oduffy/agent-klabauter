# Privacy Policy

**agent-klabauter** — a control-plane engine by [Dónal
O'Duffy](https://github.com/dbc-oduffy)

Last updated: 2027-01-01

## What this software does

The engine computes and mutates coordination state — handoffs, plans, reviews,
session records, changelogs — as files inside your own repositories. It runs on your machine,
invoked by you, by a git hook, or by an agent session you started. A resident server may stay
during sessions; it listens on this machine only.

## Data collection

This software does **not** collect user data and sends none to its makers or to anybody else: no analytics, no
telemetry, no crash reports. What it counts about its own work stays in files on your disk.

## What it connects to by itself

- **Its own updates.** While its resident server runs, the engine asks this repository on GitHub for its list of releases, at
  most every ten minutes, with `git ls-remote`. If there is a newer one, it fetches the program for your system and installs it.
  GitHub sees what it sees of any `git fetch`: your address and, if you use one, your login.
  `agent-klabauter engine-roll --hold "<reason>"` stops this until `agent-klabauter engine-roll --release-hold`. With
  `COORDINATOR_WARM=0` there is no resident server and so no such look.
- **What is left of your subscriptions.** After you worked with an agent vendor's command-line tool, the resident server
  asks that tool how much of your allowance is left, at most every 20 minutes. It asks its own service, with your own
  login. No model runs for it. With `COORDINATOR_WARM=0` there is no resident server and nothing is asked.
- **Pushes, on a machine set up to develop the engine or the plugin.** There, commits on your own working branches are
  pushed to the remote of their repository without being asked. On every other machine they are not. `push-hold set`
  stops all pushes of a repository.
- **Your other machines, if you linked any.** To reach one that does not answer at its known address, the engine asks the local
  network for it by name (mDNS). Without linked machines it does not.

## What it sends because you asked

Commands that push, send a memo to another repository, open a pull request or talk to another of your machines do so
over your own `git`, `gh` and `ssh`, with your own logins.

## Where your data goes

Everything the engine writes is on your own disk:

- **Work-state artifacts** — in your project's own working tree. If you commit and push them, they go where you push.
- **Machine-local settings and logs** — in a settings directory in your home directory.

**It writes private text into your repositories,** where a commit could publish it: what you type, in `.coordinator-local/`, and
in a repository that the settings name as `repos.<name>`, Claude's memory files beyond the fifth, in `state/lessons/`. git ignores
neither by itself.

**It deletes none of your files by age unless you ask for it.** Automatic tidying is off until the setting `native.tidy` is `yes`,
and even then it works only on a machine set up to develop the engine or the plugin, and in a repository only if the settings name it.
Claude Code itself deletes old sessions, as its own setting `cleanupPeriodDays` says. [`INSTALL.md`](INSTALL.md) says more.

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
