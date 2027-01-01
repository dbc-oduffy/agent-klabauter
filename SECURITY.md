# Security Policy

## What this repository contains

One native program for each system, `agent-klabauter`, its documents, and the Python files of the engine before it. The
program's own source is not here. Calls run on your machine. A server starts with
the first call of the installed program and stays for a day after the last one. It listens on a local socket or named pipe
and on loopback (127.0.0.1) HTTP, not on a network interface.

It is ordinary software that runs with your rights: it reads and writes files, starts `git`, tests and agent programs, takes paths from
the environment and from settings of the machine, and is called by commit hooks and agent sessions. It also looks for new releases and
installs them; [`PRIVACY.md`](PRIVACY.md) describes what it connects to.

## Supported versions

The most recent release is supported. There is no long-term-support branch.

## Reporting a vulnerability

Report privately first, please — do not open a public issue for an exploitable finding.

Use GitHub's [private vulnerability
reporting](https://github.com/dbc-oduffy/agent-klabauter/security/advisories/new) on this
repository. If that is unavailable to you, open an issue containing only a request for a
private channel, with no technical detail.

Useful things to include: the version or commit, the operation invoked, what an attacker
controls, and the impact. A proof of concept helps but is not required.

Expect an acknowledgement within a few days. This is a small project maintained by one
person, so please do not expect enterprise response times; a fix will be prioritised over
process.

## In scope

- Path traversal or arbitrary file write through op parameters.
- Command injection wherever it starts `git` or another program.
- Secret or credential leakage into artifacts, logs, or published output.
- Privilege or trust-boundary escapes in the guard, hook, and sandbox surfaces.

## Out of scope

- Findings that require an attacker who already has arbitrary code execution as the same
  local user. At that point the attacker does not need this engine.
- Denial of service through deliberately malformed local input.
- Issues in the third-party dependencies listed in `NOTICE.md` — report those upstream.
- Issues in Claude Code itself — report those to
  [Anthropic](https://github.com/anthropics/claude-code/issues).

## Disclosure

Coordinated. Once a fix is available, credit is offered to the reporter unless anonymity is
preferred.
