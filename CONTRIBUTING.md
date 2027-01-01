# Contributing to agent-klabauter

Thanks for your interest. This project is small, opinionated, and genuinely happy to receive
patches.

## Read this first: how code gets into this repository

This repository is **published from an upstream working tree, not edited in place.** A
publish run syncs files one direction — upstream to here — and a file that differs is
overwritten.

The practical consequence: **a PR merged into this repository will be reverted by the next
publish unless the change is also integrated upstream.** That is a property of the pipeline,
not a comment on your patch. So the flow is:

1. You open a PR here.
2. The maintainer reviews it here, in the open, on your diff.
3. On acceptance, the change is integrated upstream and comes back out on the next publish.
4. Your PR is closed as merged-upstream, with the commit that carries it named in the thread.

Your work is not lost and your authorship is not erased — but the commit SHA that lands is
not the one you pushed. If that bothers you, say so in the PR and it can be handled
differently. Better to know before you spend an evening on it.

## Patches and hotwires — send them back, even rough

Install and setup lean on agents on purpose. A script-only install turned into whack-a-mole:
it worked on the author's machine and broke in small, machine-specific ways on everyone
else's. Handing the install to an agent that can read errors and adapt routes around that —
but it means *your* machine is where the remaining rough edges get found.

So: **if something does not work, patch it. Hotwire whatever you need to get running locally
— you have our blessing.** Then send the fix back. Three ways, in rough order of preference:

1. **Open a PR** with your patch, if it is a document or a text (see below).
2. **Open an issue** describing what broke and what you changed.
3. **Leave a note** — a paragraph pasted into an issue is plenty.

**Do not polish it, and do not worry about whether the code is "good."** We mean that
literally. The valuable part is the *what, how, and why*: what you were trying to fix, how
you worked around it, and why the original failed on your setup. A throwaway hack carries
all three — far more than a one-line bug report ever could — and a proper fix can be
generalised from it. A rough patch you actually sent beats a clean one you did not.

If an agent did your install, it is well-placed to write this up: it has the error in
context and made the fix. Ask it to draft the PR or issue for you.

## What is here, and what is not

This repository has the finished program for Windows, macOS and Linux, its documents and its installation. **The program's
source, in Rust, is not here.** So a pull request can change a document or a text; for the program itself, an issue is the
patch. A good one has:

- what you called, what it answered, and what you expected;
- your release (`tag` in `~/.agent-coordinator-settings/machine-local/engine-release.json`;
  no such file yet: the commit of your clone), your system, and which agent host you use;
- what `agent-klabauter doctor` and `agent-klabauter install --check` say;
- how you got around it, if you did.

Look through it before you send it: both answers name your folders and repositories.

## What we are looking for

- **Portability** — especially Windows. A shell started on the commit, session, or ceremony path is treated as a defect
  here, not a wart.
- **Operations that are missing** — coordination rules that live in prose and could compute their own answer instead.
- **Wrong answers and unclear refusals** — a refusal of legitimate work is a bug in the engine.
- **Documentation** — clarifications, examples, worked walkthroughs. Name a function or a heading, not a line number, and no
  path that exists on one machine only.

## Pull request policy

`main` is protected. All changes land via PR.

- **Maintainer approval required.** Every PR needs an approving review from @dbc-oduffy.
  Approvals are dismissed when new commits are pushed.
- **No force pushes, no branch deletion, conversations must be resolved.**

For substantial changes, open an issue first to discuss direction. Drive-by typo fixes and
obvious bugs do not need this; new operations, behavioural changes, or restructures do. It
saves both sides from a PR that gets closed for heading somewhere the project is not going.

## Licensing of contributions

Contributions are accepted under the same terms as the project: Apache 2.0 with the Commons
Clause rider (see `LICENSE`). By submitting a PR you confirm you have the right to license
your contribution on those terms. There is no CLA.

## Code of conduct

See [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md).

## Questions?

Open an issue with the `question` label.
