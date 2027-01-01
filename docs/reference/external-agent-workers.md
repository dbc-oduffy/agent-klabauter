# External workers and named reviewers

Workers use a clean checkout on an unprotected branch. Admission checks the box load and any
live Group EM's slot grant, then creates or reuses `work/<host>/worker-<agent>-<date>`.
The launcher refuses dirty shared trees before changing branches. Run from the target project:

```console
python /path/to/coordinator/bin/agent-worker-launch.py codex --session-id SESSION --run RUN -- -m gpt-6.1-sol
```

On Windows invoke the PowerShell script by path from the existing interactive PowerShell:

```powershell
& 'C:\path\coordinator\bin\agent-worker-launch.ps1' -Agent codex -SessionId SESSION -Run RUN -NativeExecutable 'C:\path\codex.exe'
```

The Python helper only prepares admission, branch and argv. PowerShell launches the native `.exe`
directly. `.cmd` wrappers and Python as the interactive parent violate the console input contract;
see [interactive launch chain](interactive-launch-chain.md). The native executable must already be
installed and authenticated. Substitute `grok`, `agy`, `mistral` (CLI `vibe`) or `muse` for the other supported worker providers; `headless-em-launch.py` takes the same families as an EM launch, with Claude.
Their autonomous flags are documented in `agent_pipe.worker_mode.WORKER_ARGV_SOURCE`.

Named reviewer routing is optional. Set `COORDINATOR_REVIEWER_PROVIDER` in the caller environment
before emitting the workflow, for example `coordinator:staff-eng=codex`, or `*=agy` for all eligible
reviewer personas. Exact entries override the wildcard. Unset routing retains the existing reviewer
provider. The emitted workflow submits the persona definition and brief through
`codex_runner.start` with mode `named-review`, then reads `codex_runner.result` until completion.
Each op-relay call executes one engine command. Provider execution runs in the detached worker,
returns the persona's ordinary verdict/findings, and never applies fixes.

A direct engine request has this shape (use the warm `coordinator-invoke` installed on the host):

```json
{"mode":"named-review","repo_root":"/absolute/project","agent_type":"coordinator:staff-eng","provider":"codex","model":"gpt-6.2-sol","brief":"Review the plan at docs/plans/example.md","verdicts":["READY","READY_WITH_CONCERNS","NOT_READY"]}
```

Pass that JSON to `coordinator-invoke codex_runner.start --params-file REQUEST.json --bare`.
Read the returned handle with
`coordinator-invoke codex_runner.result '{"run_id":"named-review-<12 hex characters>"}' --bare`.
A `running` result means read again later; terminal failures remain explicit failures.
Use the actual persona schema's verdicts, or omit the optional list.
The provider binary and the named persona definition must be available in the worker's settings home.

`agent_pipe.model_tiers` records supported model routing roles and their sources. Codex uses Luna
for the fast role and Sol for both workhorse and frontier (Opus-tier roles, EM included). Astra,
priced near twice Opus, routes no role and is an explicit choice by model name. Terra's quality tier is unknown.
Grok routing roles, checked against `grok models` on 2026-11-23: `grok-4.5` fast, `grok-4.7-build-fast` workhorse, `grok-4.7` frontier. A headless EM and `grok-coordinator` plan on the frontier id at high effort. An autonomous worker executes on the workhorse id at medium effort. A workflow stage passes its own tier and effort through. A tier with no effort uses low, medium, or high for fast, workhorse, and frontier. Omitted model and effort stay with the CLI. `grok-4.6` is the previous generation and is not a routing tier. The old `grok-build` alias stays unattributed so historical receipts are not treated as frontier. Fable and Mythos stay unset.

Agy routing roles, checked on `agy 1.6.3` on 2026-12-23: `gemini-helium` (its slug has no 4) serves both the fast (Tier 1) and workhorse (Tier 2) roles, `gemini-4-carbon` serves the frontier (Tier 3) role (keeping `plan-author`, `staff-eng`, and EM launches on Carbon), and `gemini-4-hydrogen` and `gemini-4-neon` remain selectable via explicit `agyModel` as `standard`-attributed models (`_EXPLICIT_STANDARD`), mirroring how Codex shares Sol across adjacent tiers while keeping explicit model attribution intact, with reasoning effort passed separately via `--effort`. `agy-coordinator` (and alias `coordinator-agy`) launches `agy` with coordinator EM defaults (`--dangerously-skip-permissions`, frontier model, medium effort) via `os.execvp` on POSIX while leaving bare `agy` unchanged; native Unimatrix hooks handle live peer delivery.
No Fable/Mythos equivalent is asserted, and registry roles are operational selections rather than measured quality equivalence. DeepSeek
uses the documented Flash/Pro API IDs; this registry does not provide a DeepSeek execution adapter.
See [engine ask route](codex-engine-ask-route.md) for the complete ask-to-workflow path and
[non-Claude session identity](non-claude-session-identity.md) for caller identity propagation.

Mistral routing selects the v5 models ([DR-663](../decisions/DR-663-mistral-slots-run-the-v5-models-on-an.md),
an educated guess and not a measurement):

| Who | Model | Thinking |
|---|---|---|
| opus, planner, reviewer | `mistral-5-0-flash` | max |
| EM, sonnet, executor | `mistral-5-0-flash` | high |
| haiku, scout | `mistral-5-0-nano` | low |

A subscription that serves Flash is presumed. Each start by the `agent-klabauter` program reads Vibe's own list
(`model_catalog_cache.json` under `VIBE_HOME`, else `~/.vibe`) and takes the newest Flash or Nano in it that the plan
serves. Where the list says the plan does not serve Flash, the start is Nano with one warning line. `vibe-coordinator`
then starts the model `VIBE_COORDINATOR_MODEL` names instead, if it is set. The engine's Python workflow stages, named
reviews and `MistralAdapter` take the table's model, or Nano with the same warning where the list says the plan does not
serve that Flash; the launch scripts `headless-em-launch.py` and `agent-worker-launch.py` take the table's model without
reading the list. `mistral-large-4`
and `zai-glm-5-3` run only when named: in a worker's order, or to `vibe-coordinator` with `--model`.
[Medium 3.5](https://docs.mistral.ai/models/mistral-medium-3-5-26-04), ID `mistral-medium-3-5`,
was deprecated on 2026-10-31; its documented replacement is
[Large 4](https://docs.mistral.ai/models/mistral-large-4-0). `vibe-coordinator` (and alias `coordinator-vibe`) launch
the Mistral CLI `vibe` with coordinator EM defaults, leaving bare `vibe` unchanged.

## Unimatrix send states

A send to any worker family reports only the furthest state it observed, in these words
(`coordinator/bin/_unimatrix/observed_state.py`): `handed to` (the router or relay accepted it),
`queued, not seen` (it sits in the peer's inbox or spool), `seen at hook` (the receiver's own drain wrote
a receipt) and `replied` (a reply row cites the id). `seen at hook` is claimed only from a row the
receiver appended to `<settings home>/unimatrix/seen.jsonl`; a router, relay, bridge or Codex event never
proves it. The file is local to the receiver's box, so a send to a peer on another box reads `handed to`
or `queued, not seen` until a reply cites the id. A family with no proven receiver drain reads `queued,
not seen (no receiver receipt for this family)`. `unimatrix-send.py --status <msg_id>` prints the furthest
state across every route.
