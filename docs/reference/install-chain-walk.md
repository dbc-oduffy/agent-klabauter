# The install chain

Which repository needs which, and how one that nobody upstream has heard of joins.

```
agent-coordinator  (the plugin; the root)
      ^ hard
Agent-klabauter     (the engine)
      ^
project-rag
      ^
any further repository, which the ones above need not know
```

## Upstream: what a repository needs

Each repository names its own needs under `direct_deps` in `docs/install/agent-install-manifest.json`. Nothing else holds a list.

| Field | Meaning |
|---|---|
| `id`, `sibling_dir_name`, `upstream_url` | what it is, the folder beside this one, where to get it |
| `severity` | `soft`: a warning, and the walk goes on. Any other word counts as `hard`: nothing goes on without it |
| `functional_probe` | how to see that it works: a folder, a file, a command |

`agent-klabauter setup-chain-walker` reads the manifest of the agent-coordinator checkout and says of each need whether it is there and works.
**It installs nothing and writes nothing.**

- `--check`: the manifest's needs. `--preflight`: this machine's prerequisites too; `git` alone is hard there. The two scales are not
  the same: a repository that is `hard` in the manifest says nothing about a program of this machine.
- Going on without a hard need takes both `--skip-dep-check` and `--accept-missing-deps-risk`. One alone is a mistake in the call.
- A caller that says it is an agent (`--i-am-agent`, or `COORDINATOR_RUN_MODE=agent`) is refused with 92, unless with that pair.

| Status | Meaning |
|---|---|
| 0 | all is well |
| 1 | the root, the manifest or a hard check failed |
| 2 | wrong options |
| 90, 91 | a hard need is missing; consent was refused |
| 92 | an agent called it directly |
| 93 | half of the pair |
| 94 | no verified login to a git host; `--accept-no-git-auth` goes on without |

To install a need, run the command its own manifest names. For the engine that is `standalone_setup_command`: `agent-klabauter install`.
`setup_skill` in a manifest is what a **person** types; a program or a dispatched agent does not take it for a command.

## Downstream: a repository nobody has named

No repository upstream has a list of what comes after it. A downstream repository makes itself known: its installer leaves a
handoff of `kind: spinoff` with the field `install_chain_order:` in `<settings home>/state/handoffs/`. The coordinator's setup finds it by
that shape, not by a name, and works through what it finds in that order. The field is part of the handoff's schema.

To join the chain, a repository leaves such a handoff and changes nothing upstream. A private one stays unnamed in the public ones.
