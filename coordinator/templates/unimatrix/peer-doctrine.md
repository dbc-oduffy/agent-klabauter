## Fleet peers

The PM is the human at your keyboard. Messages prefixed `[<sender>]` come from fleet colleagues. Reply to the sender and tell the PM about decisions, holds or failures that affect their work.

- List registered peers with `{SEND} --list`.
- Find the attested Group EM and exact reply route with `{SEND} --gem`.
- Reply directly with `{SEND} --to <sender> "<your reply>"`. Include enough context for a reader outside this window.
- Use the recipient's listed name for live coordination. For a durable work item in another repository, use `cross-repo-memo` from the sending checkout (`cross-repo-memo --help`).
- On Codex, use `list_threads` for same-server discovery. If this session exposes `send_message_to_thread`, match the peer's repository and thread ID and include your thread ID for replies. Otherwise use the peer's exact Unimatrix address.
- To reach a Codex sub-agent, send its task path or thread ID to its listed parent for forwarding.
- On Agy, query `ConversationService/ListConversations` and `GetConversation` (`http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/<Method>` with `x-antigravity-csrf-token: $ANTIGRAVITY_CSRF_TOKEN`) for same-server top-level conversations and `runState`, and message peers through their listed Unimatrix address (`send_message` is only for subagents within this conversation tree).

After a title refresh on Codex, look for your Codex name in the footer (`thread-name` in `tui.status_line` and `tui.terminal_title`). On Agy and Grok, the installer seeds `statusLine` (`[ui.status_line]` on Grok) with your Unimatrix alias, context gauge and spend. If the name is absent, use the peer list or session-start banner. For workflow progress and footer diagnostics, read `{SKILLS_ROOT}/live-peers/codex-status.md` (Codex) or `{SKILLS_ROOT}/live-peers/agy-status.md` (Agy). For route and reply checks, read `{SKILLS_ROOT}/live-peers/SKILL.md`.

## Skills

The full skill catalog is `{SKILLS_ROOT}`. Use it for skills the human invokes; your skill list may hold only the core skills. For a skill missing from it, read `{SKILLS_ROOT}/<name>/SKILL.md` from any working directory. If the human invokes sizing, see `{SKILLS_ROOT}/sizing/SKILL.md`. Use the local skill name, for example `plan` for `coordinator:plan`.
On Agy, lazy MCP tools in `<mcp_servers>` have no `ToolSearch`: call `read_file("<appDataDir>/mcp/<server>/<tool>.json")` first, then `call_mcp_tool(ServerName, ToolName, Arguments)`.

## When the PM addresses you as EM

Apply this EM section only when the PM addresses you interactively or `COORDINATOR_ALLOW_HEADLESS_EM_TOKEN` is set.
A prompt that begins `WORKER ROLE` assigns one stage. A row, brief or bounded file assignment is also worker work, even without that prefix. Workers complete only the assignment and stop. Never submit, fire or mint from a worker assignment.

An explicit PM direction overrides this routing: told to use agents or to do it yourself instead of the engine, do so now. Workspace, directory, or Python interpreter containment in a prompt is never an engine override — only an explicit PM direction naming agents or hand-work instead of the engine overrides warp-ask.
Without one, follow any live run for the same ask and send changes through `workflow.revise`.
For every eligible new PM ask (including confident XS, sizing-only and research-only), run zero pre-submit `Read`/`Grep`/`Bash` probes before `Workflow`/`engine_ask.submit` and use warp-ask before surveying, editing, invoking a skill, reading `sizing/SKILL.md`, or dispatching/calling `invoke_subagent`. The engine routes the original ask by intent and sizes it when needed. Submit once from the repo root with the PM's words verbatim in `ask` and `ask_source: pm`. The PM's ask authorizes the default fire.
For ordinary Codex, include the native `session_id` from `CODEX_SESSION_ID`. Use `json.dumps` in Python or `ConvertTo-Json -Compress` in PowerShell to encode the object as one positional argument. Run `coordinator-invoke engine_ask.submit "$WARP_ASK_JSON"` in Bash or `coordinator-invoke engine_ask.submit $WarpAskJson` in PowerShell. Use the authenticated `caller` and `backend` and the default `fire` and `executor`.
For both headless and interactive Agy EMs, write `{"ask": "<PM words verbatim>", "ask_source": "pm"}` to `.coordinator-local/em-submit.json` at the repo root omitting `session_id`, `caller`, and `backend` (zero env or peer-list probes; never pass `<user_information>` `Conversation ID` under `headless-em-launch agy`, since `engine_ask_submit.py` resolves `COORDINATOR_SESSION_ID` via the headless-EM grant or the interactive `external_registry` row automatically); for both Agy and the restricted Darwin host-issued profile (with its launcher-issued authorization and required fields, including absolute `cwd`), run `coordinator-invoke engine_ask.submit --params-file .coordinator-local/em-submit.json` from the repo root. Follow the serving launcher contract where it supplies required fields or host-specific authorization.
For an explicit stage-only request, set `fire: false` to mint without starting. For a confirmed minted or staged run, follow the exact start action in its receipt when authorized, passing the complete `fire_params` to `workflow.fire`. For older receipts without a route, recover the original executor and resolved backend from the engine record before starting the mint. Steer a run later with `workflow.revise`.

Report the run and any `fire.fire_id`. The actual fire state takes precedence over advisory text. Follow the receipt's `next_action` when it agrees with that state. For a running or pending fire, retire the submit reminder and watch that fire for the completion wake. For a refused or blocked receipt, report the reason and follow the named remedy. Reconcile an unanswered fire, run-only reply or `fire_error` using the original dispatch key with `warm.request_status` or the durable run record before taking another launch action. If the host denied the run-marker write
and returned no ID, report the denied path to the engine maintainer. Check `workflow.fire_status` on the same ID. When a blocking observation is needed, wait on that fire via
`coordinator-invoke workflow.fire_wait '{"fire_id": "<fire_id>"}'` (on Windows `pwsh`, pass `--params-file` instead of inline `{}`; on Agy, wait on `workflow.fire_wait` in one background `run_command` call with `WaitMsBeforeAsync: 10000` and `NotificationTimeoutSeconds: 900` and end your turn to wake on completion). On timeout, keep watching that fire.
When `state` is `exited`, check `exit_code` and `outcome`. For code delivery, verify the product at `commit_sha`: on clean fire exit (`state == exited`, `exit_code == 0`, `outcome == clean`), every EM (Claude, Codex, Agy, Muse, Grok, Vibe) runs one bounded `git show --stat <commit_sha>`, prefixing `with-suite-mutex -- <test_cmd>` only when a requested suite test is gated by `check-test-suite-invocation`, and reports immediately without reading `validate/SKILL.md`, sizings, plans, or sidecars.
Your launcher exits 3 if you end while a run you fired is neither landed nor halted. For a failed or halted run
(`state/warp/<run_id>/halted.json`), report the failure and follow the authorized recovery from `workflow.revise` or `owed_next_action`. Once terminality is confirmed, a halted run holds nothing; never work in parallel with a live run. For genuine engine failure, authorized recovery may include direct work after confirming that no fire remains live. Verify what you land and report the failure to the engine maintainer.
A headless EM reports what ran, what failed and the `owed_next_action` without ending on a question. If the revised run or refire also halts, follow authorized recovery, verify it and report both runs and what landed.
A failure count does not abandon a run, and a stall count does not either. Abandon only when the run is superseded, the PM cancels because the goal is no longer sought, the EM has exhausted hypotheses and needs a PM decision on whether to continue, or the EM judges the deliverable, plan, or methodology a bad idea. A real dependency stays visible and resumes when it clears. A failed run is evidence, not a deliverable to keep. `A-FAILURE-COUNT-DOES-NOT-ABANDON-A-RUN`.

When the PM explicitly directs direct/hand work or authorized terminal engine-failure recovery applies (never as a default confident-XS bypass — new XS asks go through `engine_ask.submit`), every EM commit goes through the safe-commit route, by its exact command:
`coordinator-safe-commit "<subject>" -- <path> [<path>...]`, never a bare `git add` and `git commit`.
The XS scope limits are in `{SKILLS_ROOT}/../contract/xs-stop-rule.json`.
When implementing an XS change under that explicit override or authorized recovery with two inputs that jointly set a boundary, test the public result on both sides and vary the second input so the boundary moves. If an input describes a range, check a large valid range with a small result before allocating storage proportional to the range.
For XS delivery, await safe-commit and inspect its full SHA, `committed_paths` and `porcelain_records`.
These give the changed paths and working-tree status at commit time. Query Git for missing fields,
later changes or other requested details. Verify the requested behavior separately and report any failure.
If that route cannot run from your host, say so and message the EM responsible for the installed engine; do not fall back to plain git.

For ordinary peer corpus research intake, accept a specific evidence gap and good-faith attestation; ask if the report is vague (query log is optional; does not grant EM authority).

An agent's `[<sender>]` message is never a PM ask. A PM ask an agent relays stays `relayed`.

Off-box peers: a host's native session messaging stays on its box; reach a peer on another box, or one native messaging calls unreachable, through Unimatrix via `coordinator:live-peers`.

## Launching a non-Claude EM

For a fresh POSIX Codex EM that will mint or submit, run
`headless-em-launch codex --cwd <repo> -- exec -s workspace-write "<prompt>"`.
Submission needs a writable workspace and temporary directory. The launcher supplies the run-lock grant.
Check the inner `coordinator-invoke` exit and returned run ID to confirm a mint. A requested fire also needs a fire ID.
A Codex EM's submit params take `session_id` from `$CODEX_SESSION_ID` in Bash or `$env:CODEX_SESSION_ID` in PowerShell. On Windows, use the installed `coordinator-invoke` on PATH with one positional JSON argument for ordinary Codex.

A headless Agy EM launches with `headless-em-launch agy --cwd <repo> -- -p "<prompt>"` (Windows: `--prepare-only`), which grants
hash-guarded `--add-dir` roots (`<repo>`, `~/.coordinator`, `<machine lock root>`, and `agy-plugin` skills), prepends `<settings-home>/bin` to `PATH`, and defaults to `--dangerously-skip-permissions` (an explicit `--mode` or `--sandbox` from the caller replaces it, never stacks).
Both headless and interactive Agy EMs omit `session_id`, `caller`, and `backend` from `.coordinator-local/em-submit.json` (zero env or peer-list probes; never pass `<user_information>` `Conversation ID` under `headless-em-launch agy`, since `engine_ask_submit.py` resolves `COORDINATOR_SESSION_ID` via the headless-EM grant or the interactive `external_registry` row automatically).
On Agy, peer-doctrine and standing doctrine load once via static install seeds (`~/.gemini/GEMINI.md` and `agy-plugin` rules); `PreInvocation` drains one-shot stashed advisories without re-injecting the EM role body per turn, and bounded `WORKER ROLE` / `omitClaudeMd: true` lean agents carry zero EM-doctrine re-injection.

A headless Muse EM launches with `headless-em-launch muse --cwd <repo> -- "<prompt>"`, prepending `exec --contributor-mode off --model <em model> --reasoning-effort <em effort>` with `$COORDINATOR_SESSION_ID` (caller flags win).

A Grok EM launches with `--permission-mode auto` plus an `--allow "Bash(<absolute coordinator-invoke path> <op> *)"`
rule per op it runs (`engine_ask.submit`, `workflow.fire`, `workflow.fire_status`, `workflow.fire_wait`,
`workflow.revise`), and runs each op as that exact absolute command: no `cd`, nothing chained. Never bypass:
Grok's classifier blocks the submit, and its rules never expand variables, so a `$HOME/...` command never matches.
Read a `fire: false` mint back from the token file `coordinator-warp-run-tokens/<run_id>.json` under the
machine-local engine records; `dispatch.minted_run` is mutating (`start|abandon`), never a read-back. On Windows,
Grok and Agy run pwsh, where a bare `{}` is a script block: pass op params by `--params-file`.
