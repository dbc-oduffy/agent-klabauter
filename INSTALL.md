# Install

## What agent-klabauter is

Agent-klabauter is the **control-plane engine** for a fleet of repositories whose engineering
work is executed by AI agents — the `coordinator_core` Python package, a JSON-RPC 2.0 operation
registry. It is **not a plugin and not usable standalone**: it owns mechanism, and its counterpart
owns the doctrine, skills and artifact-shape contract it controls.

**The counterpart is [agent-coordinator](https://github.com/dbc-oduffy/agent-coordinator), and it
is a hard prerequisite: most mutating coordinator operations fail without this engine, and this
engine has nothing to control without it.** The two install as one chain. From a session of any
supported agent family (`claude`, `codex`, `agy`, `grok`, `muse`, `vibe`) with agent-coordinator
present, its install playbook walks the chain and delegates here for this leg. agent-coordinator's
`INSTALL.md` (§ Pick your agent) holds one playbook per family and an all-hosts path that wires
every CLI on the box in one pass.

## Release channels

- **`main`** — the release channel. A plain clone lands on it; install from it.
- **`candidate`** — public, and our nightly: the makers run it themselves for dogfooding before
  changes reach `main`. Open to anyone to track; most users should stay on `main`.

## Agent or human

**An AI agent** runs the non-interactive path (`--i-am-agent`), verifies with **Verify**, and
reports back; do not improvise beyond this file and `AGENTS.md`. **A human** runs the interactive
path, which prompts where a decision is needed. Both install the same engine.

## Install

**Prerequisite:** Python 3.11+. On Windows, first disable the App Execution Alias stubs —
Settings › Apps › App execution aliases › turn off `python` / `python3` — or `python3` resolves to
a Microsoft Store shim and every later diagnostic misleads.

```
python3 scripts/setup.py --i-am-agent      # agent path, non-interactive
python3 scripts/setup.py                   # human path, interactive prompts where needed
python3 scripts/setup.py --check           # verifies the install, one PASS/FAIL line per item; exit 1 on any FAIL
```

Windows: `python scripts\setup.py` with the same flags. The machine-readable declaration behind
these commands — dependencies, entry points, override flags — is
[`docs/install/agent-install-manifest.json`](docs/install/agent-install-manifest.json); the chain
walk is in [`docs/reference/install-chain-walk.md`](docs/reference/install-chain-walk.md).

**An older clone does not replace a newer engine.** `scripts/setup.py` installs what the clone
holds. Where the installed engine is newer, it stops with exit 99 before it changes anything and
names both source commits. After an `agent-klabauter install` that left no record, it says the
installed commit is unknown. A first install is not affected. Update the clone (`git pull`) and run
the installer again, or pass `--replace-newer-engine` to go back to the older engine on purpose.

**Where the installer looks for agent-coordinator:** a directory named `agent-coordinator` next to
this clone — so clone agent-coordinator into a sibling directory of that name — or the path given
by `--coordinator-root <path>`, or by `COORDINATOR_CLAUDE_ROOT`. Those are the flag and the
environment variable the installer reads; the variable keeps its old name.
Without it the dependency check fails loud. The documented degraded path is the explicit pair
`--skip-dep-check --accept-missing-deps-risk` (both together; one alone is an error).

**Cloning is not installing, and the order matters.** agent-coordinator's repo ships
`bin/machine-local` as a forwarder; the real resolver is deposited only once its own
install has run, which includes a restart. Until then the forwarder exits 127 with
`resolver not installed`. That is not circular: one side needs the other's clone, the other needs
its install. On a fresh machine:

1. **Clone both repos**, side by side. Clone only; neither installer runs yet.
2. **Register `repos.agent_klabauter`** at this clone — `machine-local set repos.agent_klabauter
   <path>`. Never auto-discovered; the Requirements section of agent-coordinator's playbook for your
   host gives the exact invocation.
3. **Run agent-coordinator's install** from its `INSTALL.md`: follow the playbook for the agent
   you are running as (Claude Code, Codex, agy, Grok, Muse Code or Mistral Vibe), or its all-hosts
   path. Claude Code's `/coordinator:install` is that playbook's Claude form, not the only
   entry. Restart, and confirm `machine-local` resolves. Operator identity and engagement posture
   are captured here, once.
4. **Run this repo's installer.**

Running step 4 before step 3 produces the 127 above. If this installer asks for your name or
engagement posture, you have re-entered agent-coordinator's setup; this engine's leg asks neither.
It prompts for two things only: a Homebrew-uninstall offer on macOS and the warm-engine opt-in.

**Warm engine.** The installer offers an optional resident engine that answers ops without a fresh
interpreter start. It is on by default for non-interactive installs and on at Enter for interactive
ones; nothing starts until a session begins, an idle server shuts down after 15 minutes, and
`COORDINATOR_WARM=0` always turns it off. With it off, every op falls back to a cold call.

## Verify

"Installed" and "verified working" are not the same claim. Run:

```
python3 -c "import coordinator_core; print(coordinator_core.__name__)"
python3 -m pip install '.[test]'
python3 -m pytest coordinator_core
```

The suite is marker-tiered and the tiers are not equal; read
[`docs/reference/test-tiers.md`](docs/reference/test-tiers.md) before treating a raw pass/fail
count as a verdict.

## Shared environment

On a fleet machine the shared Python environment is `.fleet-env` under this repo's root, not
`.venv` and not the system interpreter; not finding either is no evidence it is unprovisioned. Its
location is authoritative in the machine-local key `fleet_env.root`:

```
machine-local get fleet_env.root
```

## Licence

**Source-available, not open source.** Apache-2.0 with a Commons Clause rider — the rider bars
resale of the software itself, not internal use, modification, or redistribution of derivative
works. See [`LICENSE`](LICENSE) and [`COMMERCIAL.md`](COMMERCIAL.md); the licence file is
authoritative over this summary.
