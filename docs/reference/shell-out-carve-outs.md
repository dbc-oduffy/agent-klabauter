# Sanctioned shell-out carve-outs

> The closed list referenced by `AGENTS.md` § Runtime conventions. New automation is naked
> Python (3.11+); these are the ONLY sanctioned residual shell-outs. Extended only by a new PM
> ruling, never by local judgment call.
>
> Source mandate: `cross-repo/archive/2026-07-15-claude-central-em-bash-to-python-mandate.md`
> (DR-047/DR-059).

## The two governing rules

**Contingent irreducibility is not a reason — it is the migration debt itself.** A spawn whose
necessity depends on some *artifact* remaining a shell script is never carve-out material,
however irreplaceable it looks today: the correct exit is that artifact's port, not a sanction.
This is not theoretical — `claude-author`, `coordinator-initiative`, `resolve-coordinator-clone.sh`,
`prereq_probe.sh`, and `<atlas>.watch.sh` each looked irreducible and each dissolved within days
of the artifact being ported. The classes below are sanctioned because their irreducibility is
**permanent**: their subject is the interpreter or shell *itself* (c/d), the consumer is `git`
(b), or the artifact is a third party's to own (a). "Only bash can observe what this shell script
does" is true of every shell script ever written and is therefore not an argument.

**Enumeration is constitutive, not illustrative.** A site is a member only if it is **named** in
its class's `Sites:` list. A site that satisfies a class's rationale but is not named is **not**
sanctioned — it is a violation until the PM names it. Arguing membership from a class's rationale
is precisely the local judgment call this forbids.

Sites are anchored on the enclosing function (stable across edits); line numbers are hints only.

**Artifact-class disposition is a distinct question from site sanction, and this doc does not
answer it.** "May a pre-existing `.sh`/extensionless FILE persist at all?" is adjudicated by
`coordinator_core/ops/check_posix_exec_assumptions.py`'s `EXEMPTIONS` / `EXEMPT_PREFIXES`
registers, not by this doc's `Sites:` lists — those govern only "may Python spawn a shell at this
call-site?" The two governing rules above bind both questions alike: contingent irreducibility is
migration debt regardless of which register would record it, and enumeration is constitutive in
both (a granted `EXEMPTIONS`/`EXEMPT_PREFIXES` entry, not a rationale match, is what makes a file
invisible to that guard). See that module's own docstring for the artifact-side admission tests.

## Hot-path classification — commit and session-start

`AGENTS.md` § Runtime conventions: "a bash-spawning script or hook on the commit/session hot path
is **break-class**, reimplemented in naked Python as touched." That standard is stricter than
"carve-out-worthy" — a hot-path site is fix-by-default even if its rationale would otherwise
survive class (a)-(f) scrutiny. This section names the hot-path subset explicitly rather than
leaving it a property a reader has to infer per-entry.

**Session-start hot path: zero sites below touch it.** No `Sites:` entry in classes (a)-(f) runs
on SessionStart; those hooks are already naked Python outside this doc's scope.

**Commit hot path: zero *Python-side bash spawns* touch it, but one site's *generated artifact*
is what actually execs on every `git commit`.** The distinction matters because it is easy to
conflate "generates/validates a commit-time artifact" with "runs on every commit":

- The three class (b) sites (`install_meta_repo_precommit_hook.py` `main()`,
  `install_publish_repo_precommit_hook.py`'s `_FRESH_HOOK_TEMPLATE`, `edit_live_hook.py`
  `cmd_commit()`) run at **install-time or hook-edit-time** — fresh install, or an operator
  running the `edit-hook` CLI subcommand — never on a user's ordinary `git commit`. `cmd_commit()`
  in particular is a subcommand name of the edit-hook CLI, not literal `git commit` invocation;
  don't let the name imply per-commit execution.
- What DOES run on every `git commit` is the **generated hook file itself** — a `#!/bin/sh` shim
  that git execs directly. That artifact is POSIX-`sh`, not bash, and git-for-Windows ships `sh`
  on Windows — so the actual per-commit hot-path execution is already portable. This is the
  concrete fact AC9's "the only commit-path sites are POSIX-`sh` hook generators" verdict rests
  on: the *generators* are cold-path Python (with a POSIX-sh validation spawn in one case), and
  the *artifact they produce* is the true hot-path exec, and it's `sh`, twinned by construction.

No other class's sites are on either hot path — (a) and (d) are install-time, (e) is scoped
by its own text to "never on an install, ceremony, commit, or session execution path," and (f)
is an optional verification-only tool. See the per-site table below.

## Per-site classification

| Site | Class | Shape | Hot-path? |
|---|---|---|---|
| `install/first_run.py` `_install_homebrew()` | (a) | bash-specific (`curl \| bash` as-published) | No — install-time |
| `install/substrate.py` `_fnm_step()` | (a) | bash-specific (`curl \| bash` as-published) | No — install-time |
| `ops/install_meta_repo_precommit_hook.py` `main()` | (b) | POSIX-sh generic (assembles `#!/bin/sh` shim text; no subprocess spawn itself) | No — fresh-install-time; its *output* is the hot-path artifact (see above) |
| `ops/install_publish_repo_precommit_hook.py` `_FRESH_HOOK_TEMPLATE` (in `main()`) | (b) | POSIX-sh generic (shim-body constant; no subprocess spawn itself) | No — install-time; its *output* is the hot-path artifact (see above) |
| `ops/edit_live_hook.py` `cmd_commit()` | (b) | POSIX-shell generic (`sh -n` validation, narrowed from bash) | No — operator-invoked edit-hook CLI subcommand, not literal `git commit` |
| `install/first_run.py` `_bash_version_ok()` | (d) | bash-specific (interpreter self-probe) | No — install-time |
| `ops/normalize_env.py` `_ne_verify_bash_profile_repair()` | (d) | bash-specific (login-shell self-probe) | No — install-time (post-repair verify) |
| `install/prereq_probe.py` `probe_pwsh()` (pwsh leg) | (d) | PowerShell-specific self-probe | No — install-time prereq probe |
| `install/prereq_probe.py` `probe_pwsh()` (powershell.exe fallback leg) | (d) | Windows-PowerShell-specific self-probe, already the Windows leg itself | No — install-time prereq probe |
| `install/prereq_probe.py` `shell_login_env_reconstruction_source()` | (d) | zsh-specific self-probe (macOS-only path) | No — install-time |
| `install/sandbox_check.py` `_tier1b_mirror_and_cold_tier()` | (e) | bash-specific, scoped to verification harness by its own carve-out text | No — explicitly excluded from install/ceremony/commit/session paths by the class-(e) rationale itself |
| `coordinator/bin/static-check` `run_pyright()` | (f) | 3rd-party Node CLI, PATH-resolved, degrade-to-UNAVAILABLE | No — optional verification tool, not on any required path |
| `ops/gate_dimension_types.py` `_run_mypy()` | (f) | 3rd-party Python CLI (mypy), PATH-resolved via `gate_tool_resolve`, degrade-to-UNAVAILABLE | No — `gate.validate_invocable` types dimension, merge-gate cadence |
| `ops/gate_dimension_docstrings.py` `_run_ruff()` | (f) | 3rd-party CLI (ruff), PATH-resolved via `gate_tool_resolve`, degrade-to-UNAVAILABLE | No — `gate.validate_invocable` docstrings dimension, merge-gate cadence |
| `ops/gate_dimension_docstrings.py` `_run_interrogate()` | (f) | 3rd-party Python CLI (interrogate), PATH-resolved via `gate_tool_resolve`, degrade-to-UNAVAILABLE | No — `gate.validate_invocable` docstrings dimension, merge-gate cadence |
| `ops/gate_dimension_tests.py` pytest `--cov` invocation (named at landing) | (f) | pytest, resolved with its `pytest-cov` plugin (`importlib.util.find_spec`), degrade-to-UNAVAILABLE | No — `gate.validate_invocable` tests dimension, merge-gate cadence; not yet landed |
| `ops/gate_dimension_tests.py` diff-cover invocation (named at landing) | (f) | 3rd-party Python CLI (diff-cover), PATH-resolved via `gate_tool_resolve`, degrade-to-UNAVAILABLE | No — `gate.validate_invocable` tests dimension, merge-gate cadence; not yet landed |
| `coordinator/bin/suite-verdict.py` `build_verdict()` | (f) | pytest, resolved with `importlib.util.find_spec("pytest")`, degrade-to-UNAVAILABLE verdict + exit 0; ruled 2026-10-25 (G-EM under PM delegation) | No — EM-launched background job under a live tier-u grant, outside the 500ms bar |
| `coordinator/bin/suite-verdict.py` `_red_at()` | (f) | pytest bisect probe of one nodeid in a `git archive` export, same resolution and degrade path; ruled 2026-10-25 (G-EM under PM delegation) | No — same background job |
| `coordinator/bin/landed-tree-test-verify.py` `verify()` | (f) | pytest over a tree materialised from git objects, resolved with `importlib.util.find_spec("pytest")`, degrade to exit 2 (allows and says so, DR-402) | No — EM-run pre-land verifier, never an engine op; pytest cannot run inside the commit op's 500ms bar |
| `coordinator/bin/statusline.py` `_run_inner()` (`shell=True` leg) | (h) | operator-supplied command string, shell parsing by definition | No — statusline delegation, outside the commit and session-start paths |
| `coordinator_core/rea_ingest/ghidra_runner.py` `_spawn_headless()` (ghidra_runner) | (f) | 3rd-party analysis CLI (Ghidra `analyzeHeadless`), resolved via `GHIDRA_INSTALL_DIR` or PATH, degrade-to-UNAVAILABLE; static analysis only. **PM ruling 2026-11-02** (rea ask 2): "yes, you may use the headless analyzer, you can add it". Same ruling: permissive by design, so no forced process confinement and no forced project deletion ("we are not thinking about it for that use case") | No — rea ingest, operator- or skill-invoked; bulk analysis, outside the 500ms bar |

## Adversarial standard applied — no carve-out fails it

Applying the same adversarial standard the plan's `EXEMPTIONS` register audit applies (a carve-out
survives only if its irreducibility is permanent, not merely inconvenient-to-port): every site
above is cold-path already, so none is subject to the hot-path fix-by-default rule in the first
place. Within the cold-path set:

- (a) installer sites are permanently irreducible — reimplementing a 3rd party's installer logic
  is drift-prone churn the mandate's own text excludes, not carve-out convenience.
- (b) sites' `sh` shape is required by git's own hook-exec contract (git execs hooks via `sh` on
  every platform including Windows), so `sh` is not a portability gap to fix — it is the interop
  surface itself.
- (d) sites interrogate the interpreter/shell's own state, which has no native substitute by
  construction (asking bash its own version, or a login shell its own reconstructed PATH).
- (e)'s one site is scoped by its own anti-loophole teeth to verification-harness-only, and its
  artifact is intrinsically shell-shaped (mutates the sourcing shell's own environment) — porting
  it would destroy the thing under test.
- (f)'s `static-check` site is an optional, PATH-resolved, degrade-to-UNAVAILABLE convenience
  outside `coordinator_core/`'s own gate scope. Its five DoD-gate sites are in scope of
  `coordinator_core/` but hold the same shape: each resolves its tool through
  `gate_tool_resolve`, and a missing tool yields an UNAVAILABLE dimension verdict, never a
  failure or a fallback.

No entry in this doc rests on "porting was inconvenient" — the standard this audit checked for.

## (a) 3rd-party upstream installer invoked as-published

Homebrew's and fnm's own `curl | bash` / `curl | sh -s` installer contracts, run verbatim as
upstream publishes them. Reimplementing a 3rd party's installer logic in Python is drift-prone,
negative-value churn — not our surface to own.

Sites:
- `coordinator_core/install/first_run.py` `_install_homebrew()` (~:500, Homebrew curl|bash spawn)
- `coordinator_core/install/substrate.py` `_fnm_step()` (~:1089, `curl -fsSL .../install | bash -s -- --skip-shell`)

## (b) git-hook execution surface — ONLY where git itself execs the artifact

Generating or validating a `#!/bin/sh` git-hook body, because git execs hook files via `sh` on
every platform (Windows included), so a POSIX-sh shim that execs Python **directly** adds ZERO
dependency beyond what running git hooks at all already requires.

Anti-loophole teeth (PM ruling 2026-07-21 — a contained carve-out, not a loophole for a camel to
stroll through):

- Sanctioned ONLY for (i) generating a git-hook shim body, or (ii) validating a git-hook artifact
  before installing/swapping it — never for general script execution, convenience wrappers,
  "hook-adjacent" tooling, or any artifact git itself does not exec. Proximity to hooks is not
  membership.
- Every invocation MUST name the specific hook file it acts on; an unnamed/generic target is out
  of the carve-out by construction.
- This rationale does not transfer to non-hook surfaces. If the artifact is not exec'd by git,
  this carve-out does not apply, full stop.
- Standing reduction target (see `docs/decisions/` C20 git-hook-minimization work): the *number*
  of local git hooks is itself minimized; a new local git hook requires PM approval. **(Amended
  2026-09-19 — PM ruling: GitHub Actions retired fleet-wide.** The prior text preferred migrating
  hooks to GitHub Actions CI/CD; that destination is gone. A check earning removal from local
  hooks moves to a local gate — pytest / `coordinator:validate` — never to CI.)

Sites:
- `coordinator_core/ops/install_meta_repo_precommit_hook.py` `main()` (~:190, fresh-install `#!/bin/sh` shim-body generation)
- `coordinator_core/ops/install_publish_repo_precommit_hook.py` `_FRESH_HOOK_TEMPLATE` (~:64, shim-body constant rendered in `main()`)
- `coordinator_core/ops/edit_live_hook.py` `cmd_commit()` (~:227, `sh -n` validation before an atomic live-hook swap — narrowed from `bash -n` to `sh -n` at execute)

## (c) bash-as-required-parser — RESOLVED/retired 2026-07-22, no site remains

Syntax-checking an externally-authored `.sh` script with `bash -n` where bash itself is the tool
under test — there is no native substitute for "does bash accept this syntax," so this was not
the reimplementable bridge the mandate targets; scoped strictly to parse-checking, never
execution. Its only named site, `coordinator_core/snippet_sync/verify_registry_consistency.py`
`_bash_n()`, was deleted with the retired four-script (`verify-<X>-sync.sh`) leg it parse-checked
— those scripts are retired everywhere (DoE `b644d5a9`), so there was nothing left to
parse-check.

Kept as historical record per the enumeration-is-constitutive rule: the class's site list
resolved to zero, it is not silently dropped.

## (d) interpreter/shell self-probe

Invoking bash/sh to interrogate its OWN version, presence, or login-shell environment — never to
execute a `.sh` file's logic. There is no native substitute for asking the interpreter about
itself (bash's own version banner) or for asking a fresh *login* shell whether a profile repair
took effect — the login shell is the subject under test and is unobservable from a Python
process's own env.

Anti-loophole: scoped strictly to probing the interpreter/shell's own state; the moment a spawn
hands bash a script's logic to execute, it is out of this class.

Sites:
- `coordinator_core/install/first_run.py` `_bash_version_ok()` (~:189, `[bash_path, "--version"]`)
- `coordinator_core/ops/normalize_env.py` `_ne_verify_bash_profile_repair()` (~:437, `[bash, "-lc", …]` login-shell PATH/`claude`-resolution verify after a `~/.bash_profile` repair)
- `coordinator_core/install/prereq_probe.py` `probe_pwsh()` (~:274, `["pwsh", "--version"]` interpreter version self-probe)
- `coordinator_core/install/prereq_probe.py` `probe_pwsh()` (~:305, `["powershell", "-Command", "$PSVersionTable.PSVersion.ToString()"]` legacy-fallback interpreter version self-probe)
- `coordinator_core/install/prereq_probe.py` `shell_login_env_reconstruction_source()` (~:661, `["zsh", "-lc", 'printf %s "$PATH"']` intact-login-shell PATH read used as a reconstruction anchor)

## (e) live-shell-environment artifact under test

Sourcing a shell artifact agent-klabauter's own install path **generates**, solely to assert its runtime
effect on a live shell's environment, inside install-verification harness code. Sanctioned only
because the artifact class is **intrinsically shell-shaped and therefore permanently
unportable**: the artifact's entire contract is to set variables in the shell that sources it,
which no Python process can perform or observe — porting the artifact would destroy its function,
so the contingent-irreducibility exclusion does not reach it. A native reimplementation of the
check would assert agent-klabauter's Python rather than the shipped artifact, converting a real end-to-end
assertion into a tautology and turning a green install-verification into a lie.

Anti-loophole teeth — a one-artifact carve-out, not a testing exemption:

- The artifact's contract must be **to mutate the sourcing shell's own environment** (exported
  variables, shell functions, PATH). An artifact that merely *runs* under a shell — a
  health-check script, a resolver, a probe library, a generator — is portable by definition and
  is out of this class, full stop. Being a `.sh` file is not membership.
- **Observe only, never consume.** Sanctioned solely to *assert* the artifact's behavior in a
  verification harness. A spawn whose output feeds agent-klabauter's own execution is a dependency, not a
  test, and is out of this class regardless of the artifact.
- Sanctioned **only** inside verification/sandbox harness code — never on an install, ceremony,
  commit, or session execution path.
- Every invocation MUST name the specific artifact file it sources; a glob, a directory walk, or
  a caller-supplied path is out of the carve-out by construction.
- The artifact must be one **agent-klabauter itself generates**. A third party's or a sibling repo's
  pre-existing script consumed as a dependency is out of this class — that is the shape class (e)
  exists to keep out.
- This rationale does not transfer. If the artifact under test would still function as a Python
  file, this carve-out does not apply.

Sites:
- `coordinator_core/install/sandbox_check.py` `_tier1b_mirror_and_cold_tier()` (~:1203, cold-shell `source '<sandbox>/.claude/shell/claude-author-shim.sh'` then calling the `claude()` wrapper it defines, to read back the argv it hands `claude-author`; the shim is generated by agent-klabauter's own `coordinator_core.ops.gen_claude_author_shim`)

## (f) optional 3rd-party static-verification tool, PATH-resolved, degrades to UNAVAILABLE

Invoking an optional, verification-only 3rd-party CLI (not a coordinator/agent-klabauter dependency) that
this repo's own runtime NEVER requires — resolved only via `shutil.which` (never a hardcoded
path), and required to degrade to a truthful UNAVAILABLE verdict + exit 0 when the tool is absent,
rather than fail obscurely. Distinct from class (a): this is not an installer run as-published,
it's an ordinary CLI invocation of a tool that may simply not be on the host. Sanctioned because
the artifact is a genuinely optional convenience — nothing on a hot path, install path, or test
may depend on its presence (`coordinator_core/frontmatter/tests/test_no_node_schema_shellout.py`
is the standing gate that keeps `coordinator_core/` production code free of any such dependency;
this site lives in `coordinator/bin/`, outside that gate's scan root, and calls the tool directly
rather than shelling to node).

Provenance, stated precisely — 2026-08-11. The PM directed that the gap be FIXED rather than
queued (`state/improvement-queue/2026-08-11-a-confined-executor-cannot-verify-any-st-9b6d190ee07e.yaml`,
filed and then superseded by that direction). That is authorization for the fix; the class-(f)
shape below — a new class rather than a fold into (a)-(e) — is the EM's implementing decision,
not a PM ruling on the taxonomy. If the PM would rather this list not gain a class, the site is
the thing to keep and the row is the thing to re-home.

The problem it answers: a confined dispatched executor's Bash allowlist has no path to answer a
"zero new Pyright errors" brief without an in-repo, `python3 <script>`-invocable wrapper. `pyright`
is a Node.js tool and this repo requires no Node runtime for its own work, so the resolution had to
be narrow, optional, and degrade-to-UNAVAILABLE rather than either porting pyright to Python or
abandoning static-check verdicts in briefs.

The five DoD-gate tool invocations under `gate.validate_invocable` are class-(f) sites by PM
delegation ruling (2026-09-30, under the PM-delegate). Each spawns an optional third-party tool
that `coordinator_core.ops.gate_tool_resolve.resolve_tool` resolves (`shutil.which`, or
`importlib.util.find_spec("pytest_cov")` for the pytest plugin) and that degrades to an
UNAVAILABLE dimension verdict when absent. Their per-invocation timeouts are granted in
`docs/reference/external-tool-carve-outs.md`; this entry sanctions only the shell-out shape.

Sites:
- `coordinator/bin/static-check` `main()`/`run_pyright()` (pyright, PATH-resolved via `shutil.which("pyright")`/`shutil.which("pyright.cmd")`, `--outputjson` invocation; UNAVAILABLE + exit 0 when unresolved)
- `coordinator_core/ops/gate_dimension_types.py` `_run_mypy()` (mypy over the changed `.py` set; types dimension)
- `coordinator_core/ops/gate_dimension_docstrings.py` `_run_ruff()` (`ruff check --select D1`; docstrings dimension)
- `coordinator_core/ops/gate_dimension_docstrings.py` `_run_interrogate()` (`interrogate --fail-under`; docstrings dimension)
- `coordinator/bin/suite-verdict.py` `build_verdict()` and `_red_at()` (pytest over a `git archive` export of the verdict sha / of each bisect commit; resolved with `importlib.util.find_spec("pytest")`; writes a tier-`unavailable` verdict + exit 0 when unresolved). The file's `git` plumbing (`rev-list`, `log`, `archive`) takes no carve-out and runs through `coordinator_core.git.run`, not a private runner. **Ruled 2026-10-25:** approved as class (f) by G-EM `group-em-fe` under the PM's delegation, G-EM session fe6732ef-020a-4517-8adf-20765fa4b6a9 `pm_turns.jsonl` turn 18 (2026-10-25T16:43:30Z: "Claude please act as the G-EM and don't bother me with stuff like 'should scripts run the test suite'"). Only the two pytest subprocess sites are carved out, never the git spawns.
- `coordinator/bin/landed-tree-test-verify.py` `verify()` (one pytest child over the landed tree's touched-file tests, materialised under `<repo>/scratch/landed-tree-verify/` from git objects with no git spawn; resolved with `importlib.util.find_spec("pytest")`; exit 2 when unresolved or unable to run). Only the pytest subprocess site is carved out.
- `coordinator_core/ops/gate_dimension_tests.py` pytest `--cov` and diff-cover invocations (tests dimension; not yet landed). Two sites, named here by shape only: the module does not exist, so neither can be digest-pinned. The commit that lands each adds its register row below, or the site is unsanctioned under the enumeration rule.

## (g) mutating 3rd-party cache-prune CLI, PATH-resolved, degrades to UNAVAILABLE

Invoking the cache-prune command of a 3rd-party toolchain CLI named in
`cruft_sweep._TOOLCHAIN_CACHE_TOOLS`, resolved only via `shutil.which` (never a hardcoded path),
and reached only behind the sweep's operator-confirmed `apply` gate. A tool absent from the host
degrades to a truthful UNAVAILABLE row, never a failure. This class RECORDS the 2026-08-16 PM
ruling that authorises these spawns; it does not request one.

Why (f) and (e) do not cover it: (f) is verification-only and this spawn mutates the tool's cache;
(e) is observe-only and this spawn consumes no artifact of agent-klabauter's own generation.

Anti-loophole teeth:

- Bounded to cache-prune invocations of the tools named in `_TOOLCHAIN_CACHE_TOOLS`. A tool not in
  that table, or any non-prune subcommand, is out of the class.
- The mutating call runs only when the operator has confirmed `apply`; dry-run never mutates.

Sites:
- `coordinator_core/ops/cruft_sweep.py` `sweep_toolchain_caches()` (dry-run probe + prune, two calls: ordinals 0 and 1)

## (h) operator-supplied command string, delegated verbatim

Running a command string the operator authored in their own settings (the `statusLine` command
`coordinator/bin/statusline.py` delegates to), exactly as the harness itself runs a
`type: command` statusLine: through a shell, because the string is shell syntax the operator
wrote (pipes, quoting, env expansion). No shell-free port exists — parsing it ourselves would
reimplement a shell and diverge from the harness's reading of the same string. PM-delegate ruling
2026-10-06 (row `2026-08-31-tf-warm-serve-violations-and-an-unregistered-sh-spawn`).

Anti-loophole teeth:

- The command string must originate from the operator's own configuration and be passed through
  unmodified. A string agent-klabauter composes, templates, or interpolates is out of the class.
- Sanctioned for the `shell=True` fallback leg only; the Windows leg that resolves `bash` and
  invokes it directly is not in the register (`SHELL_UNKNOWN`, not gated).
- Does not transfer to any other delegate-a-command surface; each is named or it is a violation.

Sites:
- `coordinator/bin/statusline.py` `_run_inner()` (`subprocess.run(command, shell=True, ...)`, ordinal 1; operator's statusLine command)

## (i) the Unimatrix box transport's single ssh site

The one ssh spawn in this repo: `box_transport._run`, the transport behind `node_transport.select`
(Unimatrix box access, from `3e4c24d918`). The remote-engine fallback rides it and adds no other
remote mechanism. PM ruling 2026-11-04T14:58:48Z (run `ask-20261104T145244-87bdaa`), verbatim:

> we can add ssh stuff if it is contained, I guess, but I don't want unlimited ssh going on.  we already have a system for remote box access with example-retrieval-repo, with unimatrix, so I don't know why we need more stuff

The spawn is `shell=False` with an argv list, so it is not shell-shaped and has no machine-readable
register entry; this class records the ruling and its limits. The limits are enforced in code at
`box_transport._run` / `_remote_invoke`, with one test per limit in
`coordinator_core/group_em/tests/test_box_transport.py`, never by this prose:

- Hosts: only a box present in `box_registry`, matched on host, `invoke`, `remote_shell` and `ssh`
  (`_registered`); any other host is refused with a reason.
- Command: only that box's registered far settings-home `coordinator-invoke` with an op from the
  allowlist (`ALLOWED_OPS` or a `policy.remote_safe` op), quoted for the row's `remote_shell` (`posix` or
  `cmd`; `_remote_command`).
- Spawn shape: argv-form with `-o BatchMode=yes -o ConnectTimeout=<n>` and the row's pinned `ssh`
  binary (an `ssh` or `ssh.exe` path); never a shell (`_shape_ok` refuses any other argv).
- Concurrency: at most one in-flight call per box, fleet-wide on this machine: an `O_EXCL` lock file
  under `box_registry.lock_dir()` (a dead holder or an expired lock is reclaimed).
- Rate: `RATE_MAX_CALLS` per `RATE_WINDOW_S` per box through a shared rate-window file in the same
  directory; over it the call is refused with a reason, and a refused ssh still spends its token.
- Windows: verified on Machine-a by group-em-70.

Anti-loophole teeth:

- No second ssh site: any other `ssh` spawn is a violation until the PM names it.
- The remote-engine failover queues to the `ask_spool` and its drain, which reach a far box only
  through `node_transport.select` to `box_transport`; it spawns nothing of its own.

Sites:
- `coordinator_core/group_em/box_transport.py` `_run()` (argv0 `ssh`, `PLAIN_SPAWN`; the only ssh site)

## Machine-readable register

The block below is the parseable form of the `Sites:` bullets above, read by
`coordinator_core.spawn_policy.allowlist.load_allowlist`. **Enumeration is
constitutive, not illustrative** — this block carries the same rule as the
prose: a site that satisfies a class's rationale but is not named as an entry
below is NOT sanctioned, full stop. The parser must never be able to infer
membership from a rationale, and this block must never be treated as a
second, independent list — it is the existing register, machine-readable.

`argv_digest: null` on every entry is a deliberate, time-boxed bootstrap:
the digest cannot exist until the detector (`spawn_policy.detect`) lands.
Chunk C2b backfills every digest once it does; until then an entry matches
on `(path, enclosing, argv0, ordinal)` alone, which is weaker than a pinned
digest match. See `tasks/shell-spawn-regrowth-gate/PINNED-API.md` § "The
unpinned-digest bootstrap".

Class (c) is omitted below — it resolved to zero sites (see above) and has
no entries to seed.

Two `Sites:` bullets above are NOT represented as entries because they name
no AST-detectable spawn call — `install_meta_repo_precommit_hook.py`
`main()` and `install_publish_repo_precommit_hook.py`'s `_FRESH_HOOK_TEMPLATE`
(rendered in `main()`) only assemble `#!/bin/sh` hook-body
*text*; git execs that text as a separate process at hook-invocation time,
not as a Python subprocess call this module makes. `edit_live_hook.py`
`cmd_commit()` is the one class-(b) site with a real subprocess call and is
entered below.

```yaml shell-out-allowlist
- cls: a
  path: coordinator_core/install/first_run.py
  enclosing: _install_homebrew
  argv0: bash
  ordinal: 0
  argv_digest: "11830d9482fa"
  reason: "3rd-party installer consumed as-published (Homebrew curl|bash)"
  ruled_on: "2026-07-21"
- cls: a
  path: coordinator_core/install/substrate.py
  enclosing: _fnm_step
  argv0: bash
  ordinal: 1
  argv_digest: "eda08125d181"
  reason: "3rd-party installer consumed as-published (fnm curl|bash)"
  ruled_on: "2026-07-21"
- cls: b
  path: coordinator_core/ops/edit_live_hook.py
  enclosing: cmd_commit
  argv0: sh
  ordinal: 0
  argv_digest: "12f4f3e95915"
  reason: "sh -n validation of a git-hook artifact before an atomic live-hook swap; git itself execs hooks via sh"
  ruled_on: "2026-07-21"
- cls: d
  path: coordinator_core/install/first_run.py
  enclosing: _bash_version_ok
  argv0: <dynamic>
  ordinal: 0
  argv_digest: "d8cdba69fe01"
  reason: "interpreter self-probe: bash --version banner"
  ruled_on: "2026-07-21"
- cls: d
  path: coordinator_core/ops/normalize_env.py
  enclosing: _ne_verify_bash_profile_repair
  argv0: bash
  ordinal: 0
  argv_digest: "c660e23c1bfc"
  reason: "shell self-probe: login-shell PATH/claude-resolution verify after a ~/.bash_profile repair"
  ruled_on: "2026-07-21"
- cls: d
  path: coordinator_core/install/prereq_probe.py
  enclosing: probe_pwsh
  argv0: pwsh
  ordinal: 0
  argv_digest: "a0925537d581"
  reason: "interpreter self-probe: pwsh --version banner"
  ruled_on: "2026-07-21"
- cls: d
  path: coordinator_core/install/prereq_probe.py
  enclosing: probe_pwsh
  argv0: powershell
  ordinal: 1
  argv_digest: "0807be5774fb"
  reason: "interpreter self-probe: legacy Windows PowerShell 5.1 version banner fallback when pwsh is absent"
  ruled_on: "2026-07-21"
- cls: d
  path: coordinator_core/install/prereq_probe.py
  enclosing: shell_login_env_reconstruction_source
  argv0: zsh
  ordinal: 0
  argv_digest: "6d95989913ab"
  reason: "shell self-probe: intact macOS-default zsh login shell's own effective PATH, used as reconstruction anchor for a corrupted bash login PATH"
  ruled_on: "2026-07-21"
- cls: e
  path: coordinator_core/install/sandbox_check.py
  enclosing: _tier1b_mirror_and_cold_tier
  argv0: bash
  ordinal: 0
  argv_digest: "525a2a1c1a87"
  reason: "live-shell artifact under test: sourcing agent-klabauter-generated claude-author-shim.sh to assert its runtime effect"
  ruled_on: "2026-07-21"
- cls: f
  path: coordinator/bin/static-check
  enclosing: run_pyright
  argv0: <dynamic>
  ordinal: 0
  argv_digest: "aacb8d29a475"
  reason: "optional 3rd-party static-verification tool, PATH-resolved only, degrades to UNAVAILABLE + exit 0 when absent"
  ruled_on: "2026-08-11"
- cls: g
  path: coordinator_core/ops/cruft_sweep.py
  enclosing: sweep_toolchain_caches
  argv0: <dynamic>
  ordinal: 0
  argv_digest: "6736964dd8ae"
  reason: "toolchain cache-prune dry-run probe, PATH-resolved via shutil.which, degrades to UNAVAILABLE"
  ruled_on: "2026-08-16"
- cls: g
  path: coordinator_core/ops/cruft_sweep.py
  enclosing: sweep_toolchain_caches
  argv0: <dynamic>
  ordinal: 1
  argv_digest: "5a6e537c2ba2"
  reason: "mutating toolchain cache-prune, PATH-resolved, behind the operator-confirmed apply gate"
  ruled_on: "2026-08-16"
- cls: f
  path: coordinator_core/ops/gate_dimension_types.py
  enclosing: _run_mypy
  argv0: <dynamic>
  ordinal: 0
  argv_digest: "05a1fafdfd60"
  reason: "DoD types dimension: optional mypy, resolved by gate_tool_resolve, degrades to UNAVAILABLE"
  ruled_on: "2026-09-30"
- cls: f
  path: coordinator_core/ops/gate_dimension_docstrings.py
  enclosing: _run_ruff
  argv0: <dynamic>
  ordinal: 0
  argv_digest: "0fec16854c33"
  reason: "DoD docstrings dimension: optional ruff D1 check, resolved by gate_tool_resolve, degrades to UNAVAILABLE"
  ruled_on: "2026-09-30"
- cls: f
  path: coordinator_core/ops/gate_dimension_docstrings.py
  enclosing: _run_interrogate
  argv0: <dynamic>
  ordinal: 0
  argv_digest: "b78e5586548a"
  reason: "DoD docstrings dimension: optional interrogate coverage, resolved by gate_tool_resolve, degrades to UNAVAILABLE"
  ruled_on: "2026-09-30"
- cls: f
  path: coordinator/bin/suite-verdict.py
  enclosing: build_verdict
  argv0: <dynamic>
  ordinal: 0
  argv_digest: "04dc5b213632"
  reason: "full-suite run: pytest resolved by importlib.util.find_spec, degrades to a tier-unavailable verdict + exit 0"
  ruled_on: "2026-10-25 G-EM group-em-fe under PM delegation, session fe6732ef-020a-4517-8adf-20765fa4b6a9 pm_turns.jsonl turn 18 (2026-10-25T16:43:30Z)"
- cls: f
  path: coordinator/bin/suite-verdict.py
  enclosing: _red_at
  argv0: <dynamic>
  ordinal: 0
  argv_digest: "6339e0a5e98f"
  reason: "bisect probe of one red nodeid: pytest resolved by importlib.util.find_spec, degrades to a tier-unavailable verdict + exit 0"
  ruled_on: "2026-10-25 G-EM group-em-fe under PM delegation, /Users/example-operator/.coordinator-claude-settings/group-em/.git/coordinator-sessions/fe6732ef-020a-4517-8adf-20765fa4b6a9/pm_turns.jsonl turn 18 (2026-10-25T16:43:30Z)"
- cls: f
  path: coordinator/bin/landed-tree-test-verify.py
  enclosing: verify
  argv0: <dynamic>
  ordinal: 0
  argv_digest: "5a6e537c2ba2"
  reason: "pre-land scoped-test verifier: pytest over the committed tree, resolved by importlib.util.find_spec, exit 2 (allows and says so) when it cannot run"
  ruled_on: "2026-11-22 plan 2026-11-22-hnd-clean-archive-land-gate-40ca60 C4, class (f) by suite-verdict precedent"
- cls: h
  path: coordinator/bin/statusline.py
  enclosing: _run_inner
  argv0: <dynamic>
  ordinal: 1
  argv_digest: "5d347fd948b6"
  reason: "operator-supplied statusLine command string, delegated unmodified through a shell as the harness does; shell parsing is the contract, no shell-free port"
  ruled_on: "2026-10-06"
```

## Adjudicated and CLOSED 2026-07-21 — no longer a residual

`coordinator_core/install/substrate.py` `_write_agent_forwarder` (formerly a generated
`#!/bin/sh` bin-forwarder onto the agent-coordinator/DoE tree) was the one open scope decision
under this section. Resolved as **native port**, not a carve-out (`daca1c74`): the forwarder emits
`#!/usr/bin/env python3`. The carve-out case did not survive inspection — its `sh` shebang was
never load-bearing, because both target classes resolve their sibling `lib/` from their OWN file
location (`BASH_SOURCE[0]` / `__file__`) and are indifferent to what exec'd them. Recorded because
the set above is closed by construction: it must name what execute actually resolved, and this one
resolved to zero.

## Reconciled against the directive-verb migration — 2026-08-19

`docs/plans/2026-08-19-directives-name-an-op-not-a-cli.md` § C9 reconciled this list against
every directive-dispatch verb the plan's migration touched (`pickup_assemble`, `baton_assemble`,
the three completion tables, `consolidate_assemble`, `merge_assemble`, `backlog_grind_assemble`).
Each migration chunk (C3-C8) recorded, at the site of its own dispatch table, a live discriminator
finding of whether any of its verbs spawn `bash`/`sh` and therefore fall inside this doc's scope.
Every chunk found **none** — verbs either resolved to a registered op, called `git` plumbing
directly off a hardcoded argv, invoked an existing `coordinator/bin/*.py` script via
`sys.executable`, or (one case, `node-ceremony-gate`) spawned `node --test` — never `bash`/`sh`.

**Outcome: no entry above is obsolete, and no verb needs to be added.** Nothing in the migrated
population was ever a member of this list (its `Sites:` are install/hook-generation/interpreter-
self-probe/pyright surfaces, disjoint from the assembler `apply.py` modules by construction), so no
verb "stopping spawning" could retire an entry here, and no verb "must keep spawning" (bash/sh
specifically) was found un-listed. Per this doc's closed-list rule, that finding is recorded rather
than acted on — there is nothing to remove and nothing to flag to the PM.

## Reconciled — dist/mirror-native `PLAIN_SPAWN` git-plumbing sites, no carve-out needed — 2026-09-22

Debt row `2026-08-06-dist-spawn-sites-unowned-after-exclude-remova-6f440fe9878c`: `fb813252f`
removed `dist` from `spawn_policy.detect.DEFAULT_EXCLUDE` (see that constant's own docstring —
`dist/` here is agent-klabauter's own git-tracked publish-mirror output, not a vendored tree), which made
git-plumbing subprocess sites under `dist/mirror-native/agent-klabauter/.github/scripts/` newly
visible to the census and write-time guard. The commit's message asserted "all plain-argv, so the
standing gate is unaffected" but recorded that disposition nowhere queueable, leaving the sites
unowned. This entry is that record.

Re-walked with `spawn_policy.detect.sites_in_source` at reconciliation time: **four** sites remain,
all `SpawnKind.PLAIN_SPAWN` — confirming the commit's claim. The row's original count of five
included a fifth site, `run-tests.py`'s `main()`; that file was deleted outright by `312f151dd5`
("GitHub Actions retired — drop run-tests.py and its pin"), independent of this reconciliation, so
there is no longer a fifth site to track.

**`PLAIN_SPAWN` sites are out of scope for this doc's classes (a)-(f) and its machine-readable
register by construction** — both name only shell-shaped spawns (`SHELL_BINARY`/`SHELL_TRUE`). A
`subprocess.run(["git", …])` call with a literal or resolvable argv is already naked Python, not a
shell-out, and isn't what AGENTS.md's "no bash" rule targets.
`test_no_unsanctioned_shell_spawn.py`'s gate itself scopes to its `_SHELL_SHAPED` set
(`SHELL_BINARY`/`SHELL_TRUE`) only, so these sites were never at risk of failing it, before or
after the `DEFAULT_EXCLUDE` change. No class or register entry is added here, for the same reason
the directive-verb reconciliation above added none: there is nothing shell-shaped to sanction.

Recorded here — the artifact-to-check-against-instead-of-a-commit-message the row asked for:

- `dist/mirror-native/agent-klabauter/.github/scripts/_repo.py` `_git_files()` — argv0 `git`, `PLAIN_SPAWN`
- `dist/mirror-native/agent-klabauter/.github/scripts/check-exec-bit.py` `staged_entries()` — argv0 `git`, `PLAIN_SPAWN`
- `dist/mirror-native/agent-klabauter/.github/scripts/check-exec-bit.py` `shebanged_blobs()` — argv0 `git`, `PLAIN_SPAWN`
- `dist/mirror-native/agent-klabauter/.github/scripts/run-all-checks.py` `main()` — argv0 `<dynamic>` (forwarded argv), `PLAIN_SPAWN`

These four are publish-mirror content (`dist/mirror-native/agent-klabauter/`), owned by the
`agent-klabauter` percolate target, not authored here — this record closes the tracking gap
without editing mirror content. Any conversion or site-specific gate entry these sites might someday
need is that repo's own call, made there.

## Recorded — repo-declared comment-only verifier, PLAIN_SPAWN, no register entry — 2026-10-22

`dispatch.terminal_commit` tolerates a drifted non-`.py` path when the consumer repo's own
comment-only verifier exits zero. The spawn is recorded here, not registered:

- `coordinator_core/ops/dispatch_emit/comment_only_verifier.py` `verify_pairs()` — argv0 `<dynamic>` (the repo-declared command), `PLAIN_SPAWN`

**Outside classes (a)-(h) and the register:** the call is `shell=False` with an argv list, so it is
not shell-shaped (`SHELL_BINARY`/`SHELL_TRUE`) and `test_no_unsanctioned_shell_spawn.py` does not
see it. Nothing here is a shell-out to sanction.

**Why `external-tool-carve-outs.md` grants it nothing:** the verifier is consumer-owned code, and the
trigger is the commit path. No carve-out relaxes a spawn on that path.

It is therefore held to `terminal_commit`'s 500ms bar. The C0 spike is the evidence: max process
time 359ms at 20 pairs, 149ms at 1 pair
(`docs/research/2026-10-22-comment-only-verifier-spike.md`). Contract:
`docs/reference/comment-only-verifier-contract.md`.

## Recorded — provider-neutral ceremony composition worker

`coordinator_core/ops/session_ceremonies.py::_launch_admitted` starts exactly one
`sys.executable -m coordinator_core.session_ceremonies <request-directory>` child
with closed argv, `shell=False`, detached lifetime, and hidden Windows flags.
This is naked Python, outside shell classes (a)-(h), not a shell exemption.
The PM's all-Codex-fleet-integration assignment requires the six ceremony doors.

Admission uses `admit_before_spawn` and transfers a measured-headroom reservation
from the admitting process to the child before its native composition starts. Under a sandbox that denies the memory read, the warm
engine measures and writes the reservation (`box_memory.admit`/`register`/`release`); only an
unreachable engine admits with an advisory, recorded in `sandbox-advisory-admit.jsonl`.
The worker releases the reservation on completion. Its native driver retains
per-step admission, timeout, and suite-grant checks; the bounded launch is held
to the 500ms op bar. No arbitrary executable or caller environment is accepted.

## Recorded — fresh-box doctor spawn sites

`scripts/fresh_box_doctor.py` and `scripts/fresh_box/contract.py` spawn nothing. The probe modules
under `scripts/fresh_box/` spawn only the sites named here; each is `shell=False` argv-form, outside
shell classes (a)-(h), and is a repair or read the operator invoked the doctor to perform.

Plain-spawn sites (non-shell argv0, not gated by the regrowth detector):
- `scripts/fresh_box/probes_toolchain.py`: `git config --global` (one `--list` read shared by every
  git probe; `--global` sets on repair), `gh auth setup-git`, `python -m pip install` (test extras,
  pywin32, pyright), `winget install` (toolchain repair naming only; elevated runs belong to the EM).
- `scripts/fresh_box/probes_unimatrix.py`: `unimatrix-doctor.py` via `sys.executable`.
- `scripts/fresh_box/probes_linux.py`: `systemctl` (is-enabled reads; `mask`, `daemon-reload`,
  `enable --now` repairs), `sudo -n` (probe and repair elevation, never a password prompt),
  `loginctl` (`show-user`, `enable-linger`), `ethtool` (read; `-s wol g` repair), `nmcli`
  (active-connection read; `wake-on-lan magic` repair), `tee` (writes the wsdd unit under `sudo -n`).
  Every probe is `platforms=("linux",)`, so none spawns off Linux.

Shell-binary sites (gated; enumerated in the register block only once the call site exists):
- `scripts/fresh_box/probes_pwsh.py`: `pwsh`/`powershell.exe` self-probes (version, coordinator
  function load under a clean `PSExecutionPolicyPreference`). Resolved through
  `coordinator/lib/pwsh_resolve.py`; a new gated site is a violation until the owning row adds its
  register entry.


## Recorded — example-retrieval-repo freshness-verdict detached reader

`coordinator_core/ops/rag_freshness.py::_spawn_admitted` starts detached, closed-argv,
`shell=False` children with hidden Windows flags: the verdict-cache worker
(`sys.executable -m coordinator_core.ops.rag_freshness --fetch <repo>`, queued by
`default_verdict_fn` via `default_verdict_spawn_fn`) and example-retrieval-repo's own
remedy argv (`default_spawn_fn`; `refresh_from_release`, or `local_rebuild` with
`--semantic-scope none`). The worker's body, `fetch_and_cache`, runs
`<resolved interpreter> project_rag_cli.py freshness-verdict --cwd <repo>` with closed argv,
`shell=False` and a timeout, and caches the JSON reply atomically.
This is naked Python, outside shell classes (a)-(i), not a shell exemption; same precedent as
the ceremony worker above. The verdict costs seconds against the 500ms bar, so it never runs
on an op or hook path: the engine reads only the cached reply.

The interpreter resolves through `rag_fleet_registration.detect_example_retrieval_repo`; unresolved yields
verdict `unknown`, nothing spawned. The CLI folder is the served one
(`rag_freshness.py::served_rag_root`, from `<settings-home>/example-retrieval-repo/serve/CURRENT`), for both
the verdict and the remedy's program part; without a valid served folder it is the registered
`repos.project_rag` root and the remedy argv as replied. Each spawn passes `admit_before_spawn`
and hands its reservation to the child. Known
not-current cases on example-retrieval-repo's side: a pull-only landing does not stamp the successful-run
marker (d1050e Finding 2), and the cockpit TypeScript SCIP layer is empty; the CLI's verdict governs.

## Related, not a carve-out

The polyglot trampoline blessing ("~1-line polyglot trampoline inside an otherwise-Python CLI")
is **retired** (2026-07-21): none remain in this repo, and the actioned
`cross-repo/archive/2026-07-21-claude-central-em-cross-repo-memo-depolyglot-pure-python-agent-klabauter.md`
memo names the polyglot shape itself as legacy debt to migrate out, not a pattern to keep minting.
Interpreter resolution is via shebang, never a trampoline.
