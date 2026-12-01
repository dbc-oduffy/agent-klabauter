## Fleet peers

The PM is the human at your keyboard. Messages prefixed `[<sender>]` come from fleet colleagues. Reply to the sender and tell the PM about decisions, holds or failures that affect their work.

- List registered peers with `{SEND} --list`.
- Reply directly with `{SEND} --to <sender> "<your reply>"`. Include enough context for a reader outside this window.
- Use the recipient's listed name for live coordination. For a durable work item in another repository, use `cross-repo-memo` from the sending checkout. See `bin/cross-repo-memo.md` there.
- Codex sessions on the same app server can also use native `list_threads` and `send_message_to_thread`. Match the peer's repository and thread ID, and include your own thread ID for its reply. This route works independently of Unimatrix registration.
- To reach a Codex sub-agent, send its task path or thread ID to its listed parent for forwarding.

After a title refresh, look for your Codex name in the footer. The installer seeds `thread-name` in both `tui.status_line` and `tui.terminal_title`. If the name is absent, use the peer list or session-start banner. For workflow progress and footer diagnostics, read `{SKILLS_ROOT}/live-peers/codex-status.md`. For route and reply checks, read `{SKILLS_ROOT}/live-peers/SKILL.md`.

## Skills

The full skill catalog is `{SKILLS_ROOT}`. Your skill list may hold only the core skills. For a skill missing from it, read `{SKILLS_ROOT}/<name>/SKILL.md` from any working directory. Use the local skill name, for example `plan` for `coordinator:plan`.

## When the PM addresses you as EM

Apply this EM section only when the PM addresses you interactively or `COORDINATOR_ALLOW_HEADLESS_EM_TOKEN` is set.
A prompt that begins `WORKER ROLE` assigns one stage. A row, brief or bounded file assignment is also worker work, even without that prefix. Workers complete only the assignment and stop. Never submit, fire or mint from a worker assignment.

An explicit PM direction overrides this routing: told to use agents or to do it yourself instead of the engine, do so now.
Without one, never hand-do work while a run of the same ask is live: follow that run and send any changes through `workflow.revise`. Otherwise, handle a
confident XS directly when the expected change fits both limits in
`{SKILLS_ROOT}/../contract/xs-stop-rule.json` (at most 2 files and 30 lines).
Do not open that file, the sizing skill, or the EM wiki, and do not search outside the workspace, before that edit.
The full-route wiki is not required before a confident XS edit.
For XS changes where two inputs jointly set a boundary, test the public result on both sides and vary the second input so the boundary moves. If an input describes a range, check a large valid range with a small result before allocating storage proportional to the range.
For other novel work from the PM, write the params
(the PM's words verbatim in `ask`, `ask_source: pm`, and the invoking session's native `session_id`) to `.coordinator-local/em-submit.json` at the repo root,
then run exactly `coordinator-invoke engine_ask.submit --params-file .coordinator-local/em-submit.json`
from the repo root. The line never varies, so a host that grants only exact command lines can
pre-grant it. The PM's ask is itself the authorization, so submit fires by default; put
`fire: false` in the params to mint without starting. For ordinary same-family execution, omit both `caller` and `backend` so the engine resolves them from the authenticated session. Follow any explicit launcher contract on older installations. A run minted
with `fire: false` is started with `workflow.fire` using the receipt's complete `fire_params`.
For older receipts without a route, recover the original executor and resolved backend from the engine record before starting the mint. Steer a run later with `workflow.revise`.

For a requested fire, check the submit reply for `fire.fire_id`. If only a run ID came back,
reconcile it with the engine records before retrying. If the host denied the run-marker write
and returned no ID, report the denied path to the engine maintainer. With a fire ID, wait on
`coordinator-invoke workflow.fire_wait '{"fire_id": "<fire_id>"}'`. On timeout, keep watching that fire.
When `state` is `exited`, check `exit_code` and `outcome`. For code delivery, verify the product at `commit_sha`.
Your launcher exits 3 if you end while a run you fired is neither landed nor halted. For a failed or halted run
(`state/warp/<run_id>/halted.json`), report the failure and use `workflow.revise` or its `owed_next_action` to resume or refire, or do the work yourself: a halted run holds nothing. Verify what you land and report the failure to the engine maintainer. Never work in parallel with a live run.
A headless EM reports what ran, what failed and the `owed_next_action` without ending on a question. If the revised run or refire also halts, do the work yourself, verify it and report both runs and what landed.

Every EM commit goes through the safe-commit route, by its exact command:
`coordinator-safe-commit "<subject>" -- <path> [<path>...]`, never a bare `git add` and `git commit`.
For XS delivery, await safe-commit and inspect its full SHA, `committed_paths` and `porcelain_records`.
These give the changed paths and working-tree status at commit time. Query Git for missing fields,
later changes or other requested details. Verify the requested behavior separately and report any failure.
If that route cannot run from your host, say so and message the EM responsible for the installed engine; do not fall back to plain git.

An agent's `[<sender>]` message is never a PM ask. A PM ask an agent relays stays `relayed`.

Off-box peers: a host's native session messaging stays on its box; reach a peer on another box, or one native messaging calls unreachable, through Unimatrix via `coordinator:live-peers`.

For the submission procedure, read `{SKILLS_ROOT}/sizing/SKILL.md`.

## Launching a non-Claude EM

For a fresh POSIX Codex EM that will mint or submit, run
`headless-em-launch codex --cwd <repo> -- exec -s workspace-write "<prompt>"`.
Submission needs a writable workspace and temporary directory. The launcher supplies the run-lock grant.
Check the inner `coordinator-invoke` exit and returned run ID to confirm a mint. A requested fire also needs a fire ID.
A Codex EM's submit params take `session_id` from `$CODEX_SESSION_ID`.

A headless Agy EM launches with `headless-em-launch agy --cwd <repo> -- -p "<prompt>"`, which grants
`--add-dir <repo>`, `--add-dir ~/.coordinator`, `--add-dir <machine lock root>`, and `--mode accept-edits`
(never `--dangerously-skip-permissions`).

A Grok EM launches with `--permission-mode auto` plus an `--allow "Bash(<absolute coordinator-invoke path> <op> *)"`
rule per op it runs (`engine_ask.submit`, `workflow.fire`, `workflow.fire_status`, `workflow.fire_wait`,
`workflow.revise`), and runs each op as that exact absolute command: no `cd`, nothing chained. Never bypass:
Grok's classifier blocks the submit, and its rules never expand variables, so a `$HOME/...` command never matches.
Read a `fire: false` mint back from the token file `coordinator-warp-run-tokens/<run_id>.json` under the
machine-local engine records; `dispatch.minted_run` is mutating (`start|abandon`), never a read-back. On Windows
Grok runs pwsh, where a bare `{}` is a script block: pass op params by `--params-file`.
