#!/usr/bin/env python3
"""scripts/cloud_setup.py — the cloud provisioning entrypoint for the engine.

Purpose: this is the single decision-carrying artifact behind the bash pasted into a
claude.ai cloud environment's Setup script field (docs/install/cloud-environment.md, C3).
That field "runs when a new cloud session starts, before Claude Code launches"
(https://code.claude.com/docs/en/cloud-environments) — this module IS what runs there.

Targets exactly one host: Ubuntu 24.04, running as root, the documented cloud VM. It is a
cloud PROVISIONING entrypoint, not a portable installer, and must never become the install
path for a developer workstation — that stays scripts/setup.py. See
docs/plans/2026-09-06-a-deterministic-cloud-install-for-the-engine.md
§ "The PEP-668 gate, and how it closed" and
docs/install/cloud-environment.md for why
this file is the only caller permitted to assert the container opt-in.

Four facts (docs/research/spike-verdicts/2026-09-06-cloud-environment-setup-script-installs-the-engine.md)
shape every decision below:
  1. The script runs ONCE and the filesystem is snapshotted. A process does not survive;
     a file does. Anything durable is a disk write; a warm engine is measured, not relied on.
  2. The env-var block is NOT readable from the setup script's own shell
     (anthropics/claude-code#55440, closed as not planned). COORDINATOR_ENGINE_ROOT and
     COORDINATOR_SETTINGS_HOME are set by THIS script, in its own process environment,
     before invoking scripts/setup.py.
  3. Exit zero is mandatory. A non-zero exit here means the cloud session fails to start.
     Every failure is a RECORDED failure that still exits 0 — see `run_step`.
  4. A genuinely closed stdin raises RuntimeError, not EOFError (measured, this repo,
     2026-09-06) — scripts/setup.py's own C2 chunk fixes its two input() sites for this;
     this module never calls input() at all, so it is unaffected but shares the same
     closed-stdin operating assumption (no prompt, ever).

Negative-spec:
  - Not a general installer. Never wire this into a workstation's install-doc surface.
  - A warm engine started here does not survive the snapshot (a process does not outlive
    the setup run), so this script never relies on one: it may start one only to MEASURE
    it (`Report.warm_engine`, measured_in "setup-session"). A restored session is warm
    from its 2nd engine call via spawn-on-miss; a SessionStart hook is the durable route.
  - Never lets a failed step raise past `run_step` / `main`. `main` always calls
    ``sys.exit(0)`` at the end, unconditionally, whatever the recorded verdicts say.
  - Never writes ``PIP_BREAK_SYSTEM_PACKAGES`` (or any pip env var) into the child
    environment for the setup.py subprocess. The container opt-in is a single argv flag
    (``--i-assert-no-other-consumer``) passed explicitly; nothing rides in via env,
    which `_run_pip` would inherit invisibly.
  - Never declares its own dependency list. scripts/setup.py derives deps from
    pyproject.toml at run time specifically so the set cannot drift — re-declaring
    them here would reintroduce that drift. This module runs no `pip install` itself.
  - The host precondition below is a NEGATIVE check (refuse unless proven safe), never a
    positive "is this a container" detection — the latter is rejected because a
    misdetect there would wrongly ADMIT a workstation. A negative check can only
    wrongly REFUSE a real container, which is loud and recoverable.
  - Never fetches the engine corpus in the foreground, and never fetches it itself.
    The full corpus is the lazy tier (`Report.corpus`). When a mounted repo needs
    Unreal retrieval, `start_ue_retrieval_install` starts the UE addon's own
    installer detached for the light tier (structural index and docs band).

Two halves, one script. The steps above `main`'s doctrine rows land a working COORDINATOR
and no retrieval; the rag rows after them land the retrieval surfaces a session cannot
create for itself (MCP registration, LSP, a daemon). The ordering between the halves is a
hard constraint with its reason stated at the § "The example-retrieval-repo half" banner — read it
before moving a row.

Contract for the rag half (ratified — conform, do not re-derive): coordinator-content-repo
coordinator/docs/wiki/cloud-preboot-install-contract.md.

Spec backlink: pln-a-deterministic-cloud-install-076cf1 § C1;
Coordinator-content-repo docs/plans/2026-09-09-cloud-environment-install-mode-pre-boot.md § C8.
"""

from __future__ import annotations

import base64
import dataclasses
import contextlib
import json
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import sysconfig
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

CLONES: dict[str, dict[str, str]] = {
    "coordinator-claude": {
        "url": "https://github.com/dbc-oduffy/agent-coordinator.git",
        "dest": "/root/agent-coordinator",
    },
    "klabauter": {
        "url": "https://github.com/dbc-oduffy/agent-klabauter.git",
        "dest": "/root/klabauter",
    },
    # The retrieval half is NOT hardcoded here, deliberately. This file is
    # published to a PUBLIC mirror, so a private repository's URL cannot live in
    # it: the publish pipeline scrubs the name, and a scrubbed URL is worse than
    # an absent one because it clones something that does not exist and records
    # a failure nobody reads as "the mirror rewrote my URL". The two entries are
    # composed at run time from the environment instead, and the setup-script
    # field in the cloud-environment form is where an operator supplies them —
    # that field is private to the environment, which the published mirror is
    # not. Absent, the retrieval steps skip with a recorded verdict.
}

#: The retrieval repo's hyphenated slug, and the underscored module-name
#: prefix derived from it. Read from an env var FIRST, the real in-repo name
#: second. That ordering is what makes an operator-side override survive the
#: publish scrub: the scrub rewrites literal SOURCE TEXT (so the fallback
#: below still turns into the public placeholder in the published mirror,
#: exactly as before), but it cannot see or touch a value that only exists at
#: runtime in someone's own environment. So an operator whose Setup-script
#: bash does ``export COORDINATOR_RETRIEVAL_REPO_SLUG=example-retrieval-repo`` ahead of
#: the ``curl | python3`` line restores the real name for every retrieval-half
#: step below, with no edit to this file and no change to what gets scrubbed.
#: Unset, behavior is exactly what it was before this override existed.
RETRIEVAL_REPO_SLUG = (os.environ.get("COORDINATOR_RETRIEVAL_REPO_SLUG") or "project-rag").strip()
RETRIEVAL_MODULE_PREFIX = RETRIEVAL_REPO_SLUG.replace("-", "_")
RETRIEVAL_UE_ADDON_SLUG = f"{RETRIEVAL_REPO_SLUG}-ue-addon"

#: Where a cloud environment puts the repositories an operator selected for it.
#: DISCOVERED, not assumed: the first cut hardcoded /workspace, which does not
#: exist on this platform — the selected checkouts live under /home/user — so the
#: locate step could never have found them and every environment would have
#: reported the retrieval half absent while it was sitting on disk.
#: Ordered by specificity; the env override wins for a layout none of these match.
#: Registry key per retrieval repo, so a session resolves either checkout by
#: key rather than by a literal path this script happened to choose.
MACHINE_LOCAL_REPO_KEYS: dict[str, str] = {
    RETRIEVAL_REPO_SLUG: f"repos.{RETRIEVAL_MODULE_PREFIX}",
    RETRIEVAL_UE_ADDON_SLUG: f"repos.{RETRIEVAL_MODULE_PREFIX}_ue_addon",
}

#: The two clones' machine-local registry keys, written BEFORE the install
#: orchestrator runs. These are the trust anchors
#: `coordinator_core/trusted_root_guard.py` resolves `CLAUDE_PLUGIN_ROOT`
#: against: with neither key set, the orchestrator's own install-health phase
#: fail-loud-refuses the clone THIS SCRIPT made and aborts mid-run, leaving the
#: hook plane unwired and the content root unwritten. A clone destination this process
#: chose itself is not an untrusted root, and this is where that gets recorded
#: rather than worked around with COORDINATOR_PLUGIN_ROOT_TRUSTED=1.
CONTENT_ROOT_KEY = "repos.content_root"

TRUST_ANCHOR_KEYS: dict[str, str] = {
    "coordinator-claude": CONTENT_ROOT_KEY,
    "klabauter": "repos.agent_klabauter",
}

#: The SERVED plugin tree's own key, written for the coordinator clone in every
#: shape. `repos.content_root` and this key mean two different things that coincide
#: on a workstation and diverge here: the former names where content (schemas,
#: wikis, doctrine records) is READ from, the latter names the
#: tree a session actually RUNS. This container serves the flat published mirror,
#: which carries no `coordinator/schemas/`, no `docs/wiki/` and no decision
#: records — so registering it under the content key makes every doctrine read
#: resolve against a tree that does not carry the content, silently.
#: Same key-split reasoning as `PUBLISH_MIRROR_KEYS` below, for the same reason.
PLUGIN_MIRROR_LIVE_PATH_KEY = "plugin.mirrors.agent-coordinator.live_path"

#: The fleet-wide dev-vs-OSS discriminant, per coordinator-content-repo's own `CLAUDE.md`. Its
#: presence at a checkout's ROOT is what makes that checkout the authoring tree;
#: a repository NAME is not the test (a name is also the one thing the publish
#: scrub rewrites, so a literal here would be dead on the public mirror).
DEV_REPO_SENTINEL = ".coordinator-dev-repo"

#: Where this run's own verdicts land. A process exiting 0 is not evidence that
#: anything installed; this file is.
INSTALL_REPORT_PATH = Path("/root/cloud-setup-report.json")

#: Binaries whose absence from a SESSION's PATH silently disables a whole plane:
#: `python3` carries every coordinator hook registration, `claude` every
#: in-session `claude` spawn and verify-live's CLI probe, the two language
#: servers the LSP plugins. Resolved here, pre-boot, so the value the cloud
#: dialog's env-var box needs is determined off the image rather than
#: re-derived by hand against a session that has already booted wrong.
#: A directory enters the pinned PATH only if some binary here resolves into
#: it — a binary that lives in a toolchain dir but is missing from this list
#: drops that dir from the pin.
SESSION_PATH_BINARIES = ("python3", "claude", "pyright-langserver", "typescript-language-server")

#: Tools recorded on `report.session_tools` — informational only, unlike
#: `SESSION_PATH_BINARIES` (which gates the PATH pin). Images drift between
#: boots (`pwsh`, `zstd` have each been absent), so posture reads this boot's.
SESSION_TOOLS_INVENTORY = (
    "python3", "python", "claude", "git", "node", "npx", "npm",
    "pwsh", "powershell", "bash", "sh", "zstd", "gzip", "tar", "uv", "pip", "pip3",
)

#: Basenames of the two session-facing surfaces. `<claude_home>/rules/*.md` is
#: loaded into session context by the harness itself, with no interpreter and no
#: hook — which is the property these files are chosen for, not a convenience.
#:
#: They are separate because they mean opposite things. The VERDICT file reports
#: that something is wrong, so its presence is the signal and a clean run leaves
#: none. ORIENTATION states the ordinary shape of a cloud container — several
#: repos mounted, no single work target — which is not a fault and must never be
#: filed next to failures, where a reader infers one.
SESSION_VERDICT_RULE = "cloud-preboot-verdict.md"
SESSION_ORIENTATION_RULE = "cloud-session-orientation.md"

#: The variable a session sets to declare which mounted repo is the SUBJECT of its
#: work, the rest being present to hold the system up. Named in example-retrieval-repo's
#: namespace because example-retrieval-repo owns the resolution semantics and consumers read
#: them, never the reverse.
#:
#: Stated, never read, by this script: the cloud dialog's env-var box does not
#: reach this process, so whether a session declares a target is unknowable here.
#: The orientation surface therefore describes the contract and lets the session,
#: which can see its own environment, resolve it.
SESSION_FOCUS_ENV = "PROJECT_RAG_FOCUS_REPO"

#: The auto-compact window this script pins for a cloud container, in tokens.
#:
#: Compaction, not the handoff, is the continuity primitive in cloud: an
#: unattended session has no next turn to hand to, so the only thing that
#: keeps a long run alive is the context being folded down in place. Left
#: unset, the window resolves from the model default — up to 1,000,000 — and
#: the first compaction lands correspondingly late, which is the expensive
#: behaviour this value exists to prevent.
#:
#: The runner injects `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=80`, which does not set
#: the window: it only LOWERS the firing threshold within whatever window is in
#: force. So the two stack, and the effective cut is ~0.8 x this value, i.e.
#: ~400k tokens — an earlier cut than a desktop session wants, deliberately,
#: because a desktop operator can compact by hand and a cloud container cannot.
#:
#: The binary's own bounds are 100,000..1,000,000 and it clamps to the model
#: window, so this value must stay inside that range.
CLOUD_AUTO_COMPACT_WINDOW_TOKENS = 500_000

#: The env var and the settings key the binary resolves the window from, in
#: that order of precedence (`env` outranks `settings`). BOTH are written, from
#: the one constant above so they cannot drift: the env rung is the one no
#: later `settings`-rung resolution can outrank, and the settings key is what
#: `/autocompact` and the context UI read back — leaving it unset would make
#: the UI misreport a window that is actually in force.
AUTO_COMPACT_WINDOW_ENV = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"

#: Rung 1 of `dispatch_emit.emit.resolve_agent_type_host`. A cloud session's
#: primary directory is `/home/user`, not a git repo, so rung 3 (the
#: SessionStart head_at_start marker) never fires there and an unpinned first
#: emission degrades every `coordinator:*` agentType to general-purpose. This
#: script installs the plugin, so on this host those types always resolve.
AGENT_TYPE_HOST_ENV = "COORDINATOR_AGENT_TYPE_HOST"
AGENT_TYPE_HOST_VALUE = "coordinator"
AUTO_COMPACT_WINDOW_SETTING = "autoCompactWindow"

NETWORK_MAX_ATTEMPTS = 3
#: Ceiling for the retrieval installer subprocess, sized to sit just ABOVE that
#: installer's own internal pip ceiling so a wedged pip is reported by the layer
#: that can name the package. A ceiling is not a budget.
#:
#: example-retrieval-repo's `--cloud` mode installs its READ profile (no torch, no index-side
#: weights, no scip builds): base wheels, LSP provisioning, each addon's own
#: pre-boot step, and the serving query encoders, which it prefetches on every
#: profile.
RAG_INSTALL_TIMEOUT_S = 960
#: Measured: this step's `elapsed_s` in a cold container's `cloud-setup-report.json`,
#: before the installer prefetched its query encoders (one container, one run).
RAG_INSTALL_COLD_MEASURED_S = 347
#: external-constraint: the installer's `--cloud` run prefetches the serving query
#: encoders on every profile, about 1 GB by its own figures: the code class's pinned
#: archive (`size_bytes` in its `onnx_artifacts.json`) plus its ~550 MB size hint for
#: the text class (`prefetch_embed_model.py`).
RAG_ENCODER_PREFETCH_BYTES = 505_467_560 + 550 * 1_000_000
#: Measured on that container: the prefetch step with every encoder already cached.
RAG_ENCODER_PREFETCH_WARM_S = 22
#: Measured on that container: one 64 MiB range of the pinned encoder weights, in bytes/s.
RAG_ENCODER_FETCH_MEASURED_BYTES_PER_S = 41_000_000
#: Foreground budget for the retrieval install: the measured cold install, the
#: measured warm prefetch, and the cold encoder transfer at half the measured
#: rate. Past it the install is NOT killed for good: it is restarted detached
#: (`RAG_INSTALL_DEFERRED_LOG`) and the rest of the pipeline proceeds, so the
#: settings writes always land inside the platform's setup-script budget. A link
#: slower than half the measured rate therefore defers the install, never fails it.
RAG_INSTALL_BUDGET_S = (
    RAG_INSTALL_COLD_MEASURED_S
    + RAG_ENCODER_PREFETCH_WARM_S
    + -(-2 * RAG_ENCODER_PREFETCH_BYTES // RAG_ENCODER_FETCH_MEASURED_BYTES_PER_S)
)
#: external-constraint: the hosts the retrieval installer's `--cloud` run fetches from
#: (its `docs/install/AGENT.md`, "Network prerequisite"), each with what a session
#: does not get when the host is unreachable.
RETRIEVAL_EGRESS_HOSTS = {
    "github.com": "release downloads: the code query encoder (semantic search over code), "
                  "prebuilt repo indexes, the UE engine corpus, the clang toolchain",
    "api.github.com": "authenticated release downloads: the code query encoder, prebuilt repo "
                      "indexes, the UE engine corpus",
    "release-assets.githubusercontent.com": "every GitHub release asset (the redirect target): the "
                                            "code query encoder, prebuilt repo indexes, the UE engine corpus",
    "huggingface.co": "query-encoder metadata: semantic search cannot embed a query",
    "cas-bridge.xethub.hf.co": "query-encoder weights: semantic search cannot embed a query",
}
RETRIEVAL_GITHUB_AUTH_LOSS = (
    "private release assets: the code query encoder, prebuilt repo indexes, the UE engine corpus"
)
EGRESS_PROBE_TIMEOUT_S = 10.0
GH_AUTH_PROBE_TIMEOUT_S = 15.0
RAG_INSTALL_DEFERRED_LOG = Path("/root/example-retrieval-repo-cloud-install.log")
MACHINE_LOCAL_TIMEOUT_S = 60
#: Kill ceiling for a direct `machine-local` spawn (== coordinator_core.machine_local_spawn
#: .ML_SPAWN_TIMEOUT_S). Importable before coordinator_core, so the bound is inline.
ML_SPAWN_TIMEOUT_S = 2.0

#: Session-start probe (stdlib-only) that names a placeholder PATH in-session.
PATH_PROBE_REL = ("scripts", "cloud_path_probe.py")

RETRIEVAL_ROOT_ENV = "COORDINATOR_RETRIEVAL_ROOT"

#: `pytest-of-*` basename prefix under the system temp dir. pytest's own
#: retention keeps the last 3 base directories PER caller, which is unbounded
#: in practice across many concurrent test waves (claude-klabauter#27):
#: observed trees up to ~21G each, filling the container volume and failing
#: every subsequent Bash/Write/Edit with ENOSPC — including the harness's own
#: subprocess-output capture, which destroys in-flight executor work with no
#: diagnosable error at the point it is lost.
STALE_PYTEST_TREE_PREFIX = "pytest-of-"

#: Age floor, in seconds, below which a `pytest-of-*` tree is left alone. A
#: concurrent run may still own a tree younger than this — mtime updates on
#: every write beneath it — so only a tree this old is presumed abandoned.
STALE_PYTEST_TREE_AGE_S = 6 * 60 * 60
#: Bound on `uv cache clean`. A multi-GB cache is mostly unlinks; a clean
#: blocked past this on uv's cache lock is recorded, never waited out.
UV_CACHE_CLEAN_TIMEOUT_S = 120


#: Where the platform mounts the checkouts an operator selected for a session.
#: `/root` is NOT one: it holds this script's own clones, whose keys are
#: written by the trust-anchor step under their own names.
SESSION_SOURCE_ROOTS: tuple[Path, ...] = (Path("/home/user"), Path("/workspace"))


def session_source_roots() -> "list[Path]":
    """The operator-selected mount roots, env override first."""
    override = (os.environ.get(RETRIEVAL_ROOT_ENV) or "").strip()
    roots = [Path(override)] if override else []
    return roots + [r for r in SESSION_SOURCE_ROOTS if r not in roots]


def retrieval_search_roots() -> "list[Path]":
    roots = [*session_source_roots(), Path("/root"), Path.cwd()]
    seen: list[Path] = []
    for r in roots:
        if r not in seen:
            seen.append(r)
    return seen


@dataclass
class StepResult:
    name: str
    ok: bool
    detail: str = ""
    #: Wall-clock seconds this step occupied, recorded for EVERY step whatever
    #: its verdict. The pre-boot phase is held to a time bar, and a bar nobody
    #: measures is a memory: this field plus `_print_summary`'s rendering of it
    #: is what puts the per-step budget in the setup log, where a later
    #: verification reads it instead of re-timing the run by hand.
    elapsed_s: float | None = None


@dataclass
class Report:
    steps: list[StepResult] = field(default_factory=list)
    engine_root: str | None = None
    settings_home: str | None = None
    #: Verdict of `sweep_engine_cli_shims`: {swept: [...], skipped_foreign: [...]}.
    engine_cli_shims: dict | None = None
    #: Verdict of `link_engine_cli_shims_onto_image_path`: the image-default-PATH
    #: dir the shims were linked into, and which names were linked vs. left alone.
    engine_cli_path_links: dict | None = None
    #: Verdict of `link_machine_local_cli`: the link made (or left) for the bare
    #: `machine-local` name on the image default PATH.
    machine_local_cli_link: dict | None = None
    container_optin_requested: bool | None = None
    setup_exit_code: int | None = None
    plugin_settings: dict | None = None
    #: The authoring checkout this container mounted, if any, and what
    #: was done about it. None means a pure-consumer container — a supported shape.
    authoring_tree: str | None = None
    #: Whether the cloned engine's guard trusts a registry anchor's own root, and
    #: so whether the install orchestrator can accept the flat served mirror at
    #: all. Recorded because the refusal it causes names no empty anchor, which
    #: reads as a misconfiguration this script could fix rather than the engine
    #: version skew it is. `None` means the probe did not run.
    engine_guard_anchor_root_trust: str | None = None
    doctrine_candidates_tried: list[str] = field(default_factory=list)
    global_doctrine: dict | None = None
    #: Sum of every recorded step's elapsed time — the pre-boot phase's own cost,
    #: written to the report so it is read off an artifact, not a stopwatch.
    total_elapsed_s: float | None = None
    #: The example-retrieval-repo half. Resolved checkout path per repo name (None until
    #: located or cloned), the registry keys written, the installer's verdict,
    #: the MCP registration as read back off disk, and the corpus declaration.
    rag_roots: dict = field(default_factory=dict)
    #: Names of the /workspace checkouts when more than one was mounted and the
    #: project root could not be chosen without guessing. Empty is the ordinary
    #: case; a populated list means the fallback root was used deliberately.
    rag_project_root_ambiguity: list = field(default_factory=list)
    #: Where the session-critical binaries actually are on this image, and the
    #: PATH value the cloud dialog's env-var box must therefore carry. A
    #: determination, never an observation of the running session: the box does
    #: not reach this process, so what the session got is unknowable from here.
    session_path: dict | None = None
    #: Warm-engine measurement. Keys: measured_in ("setup-session"), running (bool),
    #: discovery_pid (int | None), ping_cold_process_ms, ping_warm_process_ms,
    #: ping_spawns, survives_snapshot (always False), restored_session_rule
    #: ("warm from the 2nd engine call via spawn-on-miss"). None = not measured.
    warm_engine: dict | None = None
    #: Door-launcher determination. Keys: bin_dir, on_session_path (bool),
    #: resolved ({name: path}), native_elf (bool), image_count, eligible_count,
    #: python_shims_remaining. None = not determined.
    door_launchers: dict | None = None
    #: Hook transport state. Keys: registrations, port, listening (bool).
    #: None = not probed.
    hook_transport: dict | None = None
    #: Whether this run left a verdict surface for the session to read, and where.
    session_verdict: dict | None = None
    #: Whether the composed PATH was pinned into `settings.json`'s `env` block,
    #: and the value pinned. Kept OFF `session_path` on purpose: that field is
    #: re-derived post-pipeline and would wipe a key written here.
    session_path_pin: dict | None = None
    #: The post-boot assertion that the hook plane is actually armed: hooks
    #: registered by `settings.json` or by the coordinator plugin's own manifest,
    #: and a resolvable content root at a rung
    #: the no-launcher fences read. The one check that converts "wired
    #: nothing" from byte-identical-to-healthy into a named failure.
    #: `content_root_bin_resolves` records (never raises) whether that root carries
    #: the `coordinator/bin` the fences exec.
    hook_plane: dict | None = None
    #: `binaries` (name -> path or None), `present`, `absent` for this boot's
    #: image. See `session_tools_inventory`.
    session_tools: dict | None = None
    #: `settings.json` hooks removed because the coordinator plugin already
    #: delivers them on the same event (`drop_double_fired_settings_hooks`).
    hook_dedupe: dict | None = None
    #: The settings-manifest env checker's verdict after its apply pass: which
    #: all-machines values it wrote and which findings remain
    #: (`apply_settings_manifest_env`).
    settings_env: dict | None = None
    #: The platform's installed-plugin record as this run left it, and whether
    #: the path it names actually resolves. Separate from `plugin_settings`
    #: because they are different files answering different questions: that one
    #: says the plugin is ENABLED, this one says where its code IS.
    plugin_install_path: dict | None = None
    #: The auto-compact window this run pinned, and through which rungs. A
    #: determination recorded the same way `session_path.env_box_value` is, so
    #: an operator reads the chosen window off an artifact rather than off code.
    auto_compact: dict | None = None
    #: The MCP entry this run wrote, independently of the clone steps.
    mcp_entry_written: dict | None = None
    machine_local_keys: dict = field(default_factory=dict)
    #: Verdict of the git-hook-fleet install step: whether
    #: `coordinator-ensure-hooks-fleet` was invoked, and — asserted against
    #: disk, never trusted off its rc — which registered repos actually ended
    #: up with a `prepare-commit-msg` hook file. See `install_hooks_fleet`.
    hooks_fleet: dict | None = None
    rag_install: dict | None = None
    #: Per-checkout verdicts of `run_declared_cloud_preboots`.
    cloud_preboots: list | None = None
    #: `deepen_shallow_checkouts`: per mounted shallow checkout, the detached fetch started.
    history_deepen: dict | None = None
    #: `start_hook_forwarder`: pid/path started, or already_bound.
    hook_forwarder: dict | None = None
    #: Verdict of `land_example_retrieval_repo_repo_bundle`: per mounted repo, whether the
    #: published structural-index bundle was pulled before the daemon could be
    #: armed. Advisory only — a failure here is recorded, never raised; see
    #: that function's docstring.
    rag_bundle_pull: dict | None = None
    #: `env.PROJECT_RAG_FOCUS_REPO` written into `settings.json` by
    #: `land_example_retrieval_repo_repo_bundle`, or the write's own failure.
    session_focus_env: dict | None = None
    #: `start_work_target_indexing`: the detached readiness worker started for the
    #: session's work targets, and the status file it keeps current.
    rag_work_targets: dict | None = None
    #: Verdict of `check_retrieval_prerequisites`: how GitHub is authenticated, the
    #: hosts that answered, and each gap with what the session is not served for it.
    retrieval_prerequisites: dict | None = None
    #: Verdict of `start_ue_retrieval_install`: why UE retrieval is needed and the
    #: detached worker's pid, status file and log; or why nothing was started.
    ue_retrieval: dict | None = None
    #: Verdicts of `pin_hook_interpreter`, `register_path_probe_hook` and
    #: `follow_engine_link_in_pth`.
    hook_interpreter: dict | None = None
    path_probe: dict | None = None
    engine_pth: dict | None = None
    #: `cap_stop_hook_once_per_session`: whether the platform stop hook carries the
    #: once-per-session block this boot.
    stop_hook_once: dict | None = None
    mcp_registration: dict | None = None
    #: The headersHelper this run armed: the helper path and the daemon-start
    #: argv baked into it. See `arm_retrieval_connect_helper`.
    connect_helper: dict | None = None
    index_hook: dict | None = None
    #: Verdict of the stale-pytest-tree reaper (claude-klabauter#27): which
    #: `pytest-of-*` trees under the system temp dir were removed vs. left
    #: alone as too young, and the bytes freed.
    pytest_tree_reap: dict | None = None
    #: Verdict of the post-install uv cache reclaim: the cache dir, bytes before
    #: and after, or why nothing was cleaned. See `reclaim_uv_cache`.
    uv_cache_reclaim: dict | None = None
    #: The engine vector store is never fetched here: it is the lazy tier, and nothing
    #: about launching a session needs it. Declared as a constant on the report
    #: rather than produced by a pipeline step — a step that assigns a literal
    #: buys timing, a failure envelope and a step-list row for no work.
    #: Review: coordinator:overengineering-reviewer (F7). The light tier a session
    #: does need is `ue_retrieval`.
    corpus: dict = field(
        default_factory=lambda: {
            "hydrated": False,
            "reason": (
                "the engine corpus is the lazy tier: nothing about the session's launch "
                "needs it, and the session can obtain it afterwards"
            ),
            "remedy": (
                "hydrate at first use; the semantic tools report a typed not-hydrated "
                "verdict until then"
            ),
            "fetched_by_this_script": False,
        }
    )

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


def host_precondition_met() -> tuple[bool, str]:
    """Refuse unless the host is Linux AND running as euid 0.

    NEGATIVE check by design: this can only wrongly REFUSE a real
    container, never wrongly ADMIT a workstation. `os.geteuid` does not exist
    on Windows — the attribute access is guarded rather than assumed.
    """
    if platform.system() != "Linux":
        return False, f"host precondition failed: platform is {platform.system()!r}, not Linux"
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None:
        return False, "host precondition failed: os.geteuid is unavailable on this platform"
    euid = geteuid()
    if euid != 0:
        return False, f"host precondition failed: euid is {euid}, not 0"
    return True, "host precondition met: Linux, euid 0"


def run_step(name: str, fn, report: Report) -> None:
    """Run one step, recording its verdict, and NEVER propagate a failure.

    Catches `Exception` and `SystemExit` explicitly (recording SystemExit's code),
    lets `KeyboardInterrupt` propagate.

    The `SystemExit` arm is unreachable from today's four steps, which all shell
    out rather than exiting in-process — the reviewer flagged it as dead and
    that reading is correct for the current call sites. It stays anyway, and
    not on general defensiveness: `except Exception` does NOT catch SystemExit
    (BaseException), so the day a step calls `sys.exit` in-process, the escape
    lands as a non-zero exit from this script, which is the one failure this
    module exists to prevent — the cloud session would not start at all. Two
    lines against that is not the same trade as an ordinary dead branch.

    This is how fact 3 (exit zero, or the cloud session fails to start) is
    satisfied without pretending a failed step succeeded.

    Returns nothing: every step must still run and be named in the report
    even after an earlier one fails (the all-steps-failing case
    `scripts/tests/test_cloud_setup_orchestration.py` pins), so short-circuiting later
    steps on an earlier failure is not this function's job.

    Every verdict carries the step's elapsed time, measured here rather than at
    each call site so no step can be added without one. A FAILED step is timed
    too: a step that blew a subprocess ceiling is exactly the one whose duration
    a later reader needs.
    """
    started = time.monotonic()
    try:
        fn()
    except SystemExit as e:
        elapsed = time.monotonic() - started
        report.steps.append(StepResult(name, False, f"SystemExit({e.code})", elapsed))
    except Exception as e:  # noqa: BLE001 - deliberate: a step must never propagate
        elapsed = time.monotonic() - started
        report.steps.append(StepResult(name, False, f"{type(e).__name__}: {e}", elapsed))
    else:
        elapsed = time.monotonic() - started
        report.steps.append(StepResult(name, True, "ok", elapsed))
    # `main` opts in: a run killed mid-pipeline leaves the report as evidence of
    # the last step that finished. Not a dataclass field, so it never serializes.
    if getattr(report, "checkpoint", False):
        _write_report_best_effort(report)


def _network_retry(name: str, attempt_fn) -> None:
    """Bounded retry for a network-touching step.

    Max NETWORK_MAX_ATTEMPTS attempts, each attempt's failure cause logged.
    Raises the last exception if every attempt fails, so the caller's
    `run_step` records it — no silent skip.

    No separate total-time budget: git clone's own `timeout=60` already
    bounds wall clock, and a second, independently-configured bound would
    trip to the same outcome (recorded failure, exit 0) as the attempt count.
    """
    last_exc: Exception | None = None
    for attempt in range(1, NETWORK_MAX_ATTEMPTS + 1):
        try:
            attempt_fn()
            return
        except Exception as e:  # noqa: BLE001 - retried explicitly, cause logged
            last_exc = e
            print(f"[cloud_setup] {name}: attempt {attempt}/{NETWORK_MAX_ATTEMPTS} failed: {e}")
    raise RuntimeError(f"{name}: all {NETWORK_MAX_ATTEMPTS} attempts failed; last cause: {last_exc}")


def _git_clone(url: str, dest: str) -> None:
    dest_path = Path(dest)
    if dest_path.exists():
        return
    result = subprocess.run(
        ["git", "clone", "--depth", "1", url, dest],
        capture_output=True,
        text=True,
        timeout=60,
        # stdin explicitly closed rather than inherited: an ambient closed fd 0
        # would otherwise let git (or a credential helper it spawns) be handed
        # an unrelated fd as "stdin".
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode != 0:
        raise RuntimeError(f"git clone {url} -> {dest} failed: {result.stderr.strip()}")
    _pin_origin_head(dest)


def _pin_origin_head(dest: str) -> None:
    """Point `refs/remotes/origin/HEAD` at the checked-out branch, offline.

    A clone of a detached-HEAD source (a platform mount) gets no `origin/HEAD`, and every
    `origin/HEAD`-relative command then fails. `set-head origin <branch>` writes the symref
    locally where `set-head -a` would query the remote. A detached clone is left alone.
    """
    head = Path(dest) / ".git" / "HEAD"
    try:
        ref = head.read_text(encoding="utf-8").strip()
    except OSError:
        return
    if not ref.startswith("ref: refs/heads/"):
        return
    branch = ref.removeprefix("ref: refs/heads/")
    subprocess.run(  # popup-intentional-last-resort: Linux-only cloud bootstrap, importable before coordinator_core
        ["git", "-C", dest, "remote", "set-head", "origin", branch],
        capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


#: The directory name the platform mounts each `CLONES` repo under when the
#: environment selects it. Keys mirror `CLONES`; values are repo basenames.
MOUNTED_CLONE_NAMES = {"coordinator-claude": "agent-coordinator", "klabauter": "agent-klabauter"}


def _mounted_clone_source(name: str) -> Path | None:
    """The mounted checkout of `CLONES[name]`'s repository, or None.

    Matched by directory name AND by the repo URL's slug appearing in the
    checkout's `.git/config` (a file read, no spawn) — a same-named directory
    of some other repository is not a source.
    """
    slug = CLONES[name]["url"].rsplit("/", 1)[-1].removesuffix(".git")
    for root in session_source_roots():
        cand = root / MOUNTED_CLONE_NAMES[name]
        try:
            config = (cand / ".git" / "config").read_text(encoding="utf-8")
        except OSError:
            continue
        if f"/{slug}" in config:
            return cand
    return None


def _seed_clone_from_mount(mount: Path, url: str, dest: str) -> bool:
    """Clone `dest` from the mounted checkout instead of the network.

    A separate tree, never the mount itself: the plugin and engine must not run
    whatever an agent later edits or checks out in the work tree. At setup time
    the mount's HEAD is the platform's fresh checkout, the same commit a network
    clone yields. `origin` is re-pointed at `url` so later fetches reach GitHub.
    False on any failure; the caller falls back to the network clone.
    """
    if Path(dest).exists():
        return True
    kw = dict(capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        if subprocess.run(["git", "clone", "--quiet", "--depth", "1", mount.as_uri(), dest], **kw).returncode:  # popup-intentional-last-resort: Linux-only cloud bootstrap, importable before coordinator_core
            shutil.rmtree(dest, ignore_errors=True)
            return False
        subprocess.run(["git", "-C", dest, "remote", "set-url", "origin", url], **kw)  # popup-intentional-last-resort: Linux-only cloud bootstrap, importable before coordinator_core
        _pin_origin_head(dest)
    except (OSError, subprocess.SubprocessError):
        shutil.rmtree(dest, ignore_errors=True)
        return False
    return True


def clone_repo(name: str) -> None:
    spec = CLONES[name]
    mount = _mounted_clone_source(name)
    if mount is not None and _seed_clone_from_mount(mount, spec["url"], spec["dest"]):
        print(f"[cloud_setup] {name}: seeded {spec['dest']} from mounted {mount}")
        return
    _network_retry(f"clone {name}", lambda: _git_clone(spec["url"], spec["dest"]))


#: Name of the platform's own per-session fresh checkout of the engine repo
#: under `/home/user`, distinct from `CLONES["klabauter"]` (this script's own
#: `/root` clone).
FRESH_ENGINE_CHECKOUT_NAME = "agent-klabauter"

#: Directory a prior run wrote sentinel trampolines into (`sweep_engine_cli_shims`
#: removes them). Still pinned onto the session PATH when it exists.
SHIM_DIR = Path("/root/.local/bin")  # abs-path-ok: single-host cloud VM entrypoint (module docstring)

#: First line of every trampoline a prior run of this script wrote; the sweep
#: removes a file only when it carries this exact line, never a foreign file.
_SHIM_SENTINEL = "# cloud_setup.py: engine-cli-shim (auto-generated, do not hand-edit)"


#: The stable symlink pinned as `COORDINATOR_ENGINE_ROOT` and the target every
#: engine CLI shim execs through. Created ONLY at setup time, pointed at the
#: frozen `/root/klabauter` clone — never at a `/home/user/...` checkout,
#: which is not mounted yet when this script runs (module docstring, fact 1).
#: A SessionStart hook (`coordinator_core.hooks.repin_cloud_engine_root`)
#: re-points this same link, atomically, onto a fresher per-session checkout
#: once one is mounted — see that module's docstring for the freshness rule.
#: agent-klabauter#67 (comments 5785027514, 5785078234).
ENGINE_CURRENT_LINK = Path("/root/engine-current")  # abs-path-ok: single-host cloud VM entrypoint (module docstring)

#: The settings home every resolver falls back to when `COORDINATOR_SETTINGS_HOME`
#: is absent (`machine_local_impl_resolve.settings_home`). Processes that do not
#: inherit `settings.json`'s `env` block — workflow-dispatched agents among them —
#: land here, so it must reach the same registry the exported var names; unlinked,
#: their `repos.*` lookups read an empty registry and fail as "not set".
DEFAULT_SETTINGS_HOME_LINK = Path("/root/.agent-coordinator-settings")  # abs-path-ok: single-host cloud VM entrypoint (module docstring)


def _create_engine_current_symlink() -> None:
    """Create/refresh the stable `/root/engine-current` symlink onto this
    script's own frozen `/root/klabauter` clone.

    Idempotent: a temp symlink is created beside the target and `os.replace`d
    onto it, so a re-run always re-creates the link atomically rather than
    erroring on an existing one.
    """
    target = Path(CLONES["klabauter"]["dest"])
    ENGINE_CURRENT_LINK.parent.mkdir(parents=True, exist_ok=True)
    tmp = ENGINE_CURRENT_LINK.with_name(ENGINE_CURRENT_LINK.name + ".tmp")
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    tmp.symlink_to(target)
    tmp.replace(ENGINE_CURRENT_LINK)


#: What a box needs for every execute workflow to compose its review stage.
REVIEW_PAYLOAD_RELPATHS = ("contract/review-roster-fragment.json", "bin")


def verify_review_payload(clone_root: "str | Path | None" = None) -> None:
    """Raise when the coordinator-claude clone lacks the review payload.

    A RECORDED failure, never a non-zero exit (fact 3): downstream,
    `emit-dispatch-workflow` already refuses to emit a workflow with no
    review stage, so the failure this names is loud at the first execute,
    and a box that cannot start at all would hide it instead. Resolves the
    content root the way `_content_root_primitive.content_root_for` does --
    inlined, because this script runs before the engine is importable.
    """
    base = Path(clone_root or CLONES["coordinator-claude"]["dest"])
    if (base / "coordinator").is_dir():
        content = base / "coordinator"
    elif (base / ".claude-plugin" / "plugin.json").is_file():
        content = base
    else:
        raise RuntimeError(f"review payload: {base} is neither a private clone nor a flat mirror")
    missing = [rel for rel in REVIEW_PAYLOAD_RELPATHS if not (content / rel).exists()]
    if missing:
        raise RuntimeError(
            f"review payload missing under {content}: {', '.join(missing)} -- "
            "every execute workflow on this box will refuse to emit"
        )


def set_engine_env(report: Report) -> None:
    """Set COORDINATOR_ENGINE_ROOT and COORDINATOR_SETTINGS_HOME in this process' own
    environment — the env-var block is not readable from the setup script's shell
    (fact 2), so this process must set them itself before invoking setup.py.

    Also (re-)creates `ENGINE_CURRENT_LINK`, since `_engine_env` now pins
    `COORDINATOR_ENGINE_ROOT` at that stable link rather than at a root chosen
    at this moment — see `ENGINE_CURRENT_LINK`'s own docstring for why.
    """
    _create_engine_current_symlink()
    engine_env = _engine_env()
    os.environ.update(engine_env)
    report.engine_root = engine_env["COORDINATOR_ENGINE_ROOT"]
    report.settings_home = engine_env["COORDINATOR_SETTINGS_HOME"]
    _link_default_settings_home(Path(engine_env["COORDINATOR_SETTINGS_HOME"]))


def _link_default_settings_home(target: Path) -> None:
    """Point `DEFAULT_SETTINGS_HOME_LINK` at `target`, atomically and idempotently.

    A real directory already there is an operator's own settings home and is
    left untouched; only an absent path or an existing symlink is (re-)pointed.
    """
    link = DEFAULT_SETTINGS_HOME_LINK
    if link.exists() and not link.is_symlink():
        return
    tmp = link.with_name(link.name + ".tmp")
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    tmp.symlink_to(target, target_is_directory=True)
    tmp.replace(link)


def _engine_env() -> dict[str, str]:
    """The engine root and settings home this script installs into, as the env
    vars every engine surface resolves them from. One derivation, read by both
    this process (`set_engine_env`) and every later session (`register_plugin_settings`).

    `COORDINATOR_ENGINE_ROOT` is pinned at the STABLE `ENGINE_CURRENT_LINK`,
    never at a root resolved at this moment — see that constant's docstring:
    the link is what a SessionStart hook can re-point later without this
    script (or any session env) needing to change.
    """
    return {
        "COORDINATOR_ENGINE_ROOT": str(ENGINE_CURRENT_LINK),
        "COORDINATOR_SETTINGS_HOME": str(
            Path(CLONES["coordinator-claude"]["dest"]) / ".agent-coordinator-settings"
        ),
    }


def sweep_engine_cli_shims(report: Report) -> None:
    """Remove the Python-source trampolines a prior run wrote into `SHIM_DIR`.

    Each engine CLI name now has one launcher: its door image, or setup.py's
    forwarder pair for an image-less name. A file carries `_SHIM_SENTINEL`
    only if a prior run of this script wrote it; any other file in `SHIM_DIR`
    (an EM's hand-wired shim, an operator's script) is never removed and is
    recorded in `skipped_foreign`. Symlinks and directories are ignored.
    """
    swept: list[str] = []
    skipped_foreign: list[str] = []
    if SHIM_DIR.is_dir():
        for entry in sorted(SHIM_DIR.iterdir()):
            if entry.is_symlink() or not entry.is_file():
                continue
            try:
                text = entry.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                skipped_foreign.append(entry.name)
                continue
            if _SHIM_SENTINEL in text:
                entry.unlink()
                swept.append(entry.name)
            else:
                skipped_foreign.append(entry.name)
    report.engine_cli_shims = {"swept": swept, "skipped_foreign": skipped_foreign}


#: A CLI the pre-boot verdict requires to resolve bare under the image default
#: PATH, the PATH a grind agent's shell carries whatever the env-var box says.
PATH_PROBE_CLI = "coordinator-invoke"


def _image_path_link_dir() -> Path:
    """The directory of the image default PATH the shims are linked into:
    `/usr/local/bin` when the default carries it, else the first writable entry."""
    entries = [e for e in _image_default_path().split(":") if e]
    preferred = "/usr/local/bin"  # abs-path-ok: single-host cloud VM entrypoint (module docstring)
    if preferred in entries:
        return Path(preferred)
    for entry in entries:
        if os.path.isdir(entry) and os.access(entry, os.W_OK):
            return Path(entry)
    raise FileNotFoundError(f"no writable directory on the image default PATH {entries!r}")


def _settings_bin() -> Path:
    return Path(_engine_env()["COORDINATOR_SETTINGS_HOME"]) / "bin"


def link_engine_cli_shims_onto_image_path(report: Report) -> None:
    """Symlink every launcher in the settings-home `bin` into a directory of
    the image default PATH, then require `PATH_PROBE_CLI` to resolve there.

    `settings.json`'s `env` PATH reaches only processes the harness spawns
    itself; Workflow-dispatched agents and their shells carry the image default
    PATH alone, so every engine CLI is "command not found" there and the commit
    stage is lost. A link on the image default PATH needs no PATH state. Runs
    after `scripts/setup.py`, which is what writes the launchers.

    A name that already exists at the link dir (an image binary, an operator's
    file, a prior run's link) is left alone, never replaced. Raises when the
    probe CLI does not resolve under the image default PATH, which `run_step`
    records into the pre-boot verdict.
    """
    source = _settings_bin()
    link_dir = _image_path_link_dir()
    linked: list[str] = []
    skipped_existing: list[str] = []
    entries = sorted(source.iterdir()) if source.is_dir() else []
    for entry in entries:
        if entry.suffix in (".cmd", ".ps1") or not entry.is_file():
            continue
        if os.name != "nt":
            if not os.access(entry, os.X_OK):
                continue
        link = link_dir / entry.name
        if os.path.lexists(link):
            skipped_existing.append(entry.name)
            continue
        link.symlink_to(entry)
        linked.append(entry.name)
    resolved = shutil.which(PATH_PROBE_CLI, path=_image_default_path())
    report.engine_cli_path_links = {
        "source": str(source),
        "link_dir": str(link_dir),
        "linked": linked,
        "skipped_existing": skipped_existing,
        "probe_cli": PATH_PROBE_CLI,
        "probe_resolves_to": resolved,
    }
    if resolved is None:
        raise RuntimeError(
            f"`{PATH_PROBE_CLI}` does not resolve under the image default PATH "
            f"({_image_default_path()}): grind agents cannot run engine CLIs. "
            f"Link the launchers in {source} into {link_dir}."
        )


MACHINE_LOCAL_CLI = "machine-local"


def link_machine_local_cli(report: Report) -> None:
    """Put the bare `machine-local` name on the image default PATH.

    Doctrine and skills call `machine-local get repos.<key>` by bare name. It is
    not an engine `coordinator/bin` CLI, so `install_engine_cli_shims` never
    covers it; the forwarder ships in the coordinator clone's `templates/bin/`.
    A name already present at the link dir is left alone. Raises when the name
    still does not resolve under the image default PATH.
    """
    forwarder = Path(CLONES["coordinator-claude"]["dest"]) / "templates" / "bin" / MACHINE_LOCAL_CLI
    if not forwarder.is_file():
        raise FileNotFoundError(f"{forwarder} absent — the coordinator clone has no machine-local forwarder")
    link_dir = _image_path_link_dir()
    link = link_dir / MACHINE_LOCAL_CLI
    linked = False
    if not os.path.lexists(link):
        link.symlink_to(forwarder)
        linked = True
    resolved = shutil.which(MACHINE_LOCAL_CLI, path=_image_default_path())
    report.machine_local_cli_link = {
        "link": str(link),
        "target": str(forwarder),
        "linked": linked,
        "resolves_to": resolved,
    }
    if resolved is None:
        raise RuntimeError(
            f"`{MACHINE_LOCAL_CLI}` does not resolve under the image default PATH "
            f"({_image_default_path()}). Link {forwarder} into {link_dir}."
        )


def _migrate_legacy_content_root(report: Report) -> None:
    """Fold a re-used home's legacy-only root into `repos.content_root`.

    `coordinator_core` is imported from the cloned engine, as `_settings_env_module`
    does. A no-op on a fresh container. Never raises: the seeding that follows
    writes the key either way, and a failure is recorded, not fatal.
    """
    try:
        try:
            from coordinator_core import content_root
        except ImportError:
            sys.path.insert(0, str(Path(CLONES["klabauter"]["dest"])))
            from coordinator_core import content_root
        result = content_root.migrate_legacy_config()
    except Exception as exc:  # noqa: BLE001 - recorded, never fatal
        report.machine_local_keys["migrate_legacy_config"] = f"failed: {type(exc).__name__}: {exc}"
        return
    report.machine_local_keys["migrate_legacy_config"] = (
        f"migrated from {result.source}" if result.migrated else "no legacy root to migrate"
    )


def seed_trust_anchor_keys(report: Report) -> None:
    """Register both clone roots in the machine-local registry BEFORE
    `scripts/setup.py` runs, so its own phases can trust them.

    THIS IS THE ORDERING SETUP.PY DEPENDS ON, not a convenience.
    `coordinator_core/trusted_root_guard.py` decides whether a resolved
    `CLAUDE_PLUGIN_ROOT` is trusted by comparing it against, among others, the
    registry keys `repos.content_root` and `repos.agent_klabauter`. Nothing on a
    fresh container has written either, so every anchor resolved empty,
    `scripts/setup.py`'s install-health phase fail-loud-refused the clone
    this very process had just made, and the run aborted with the hook plane
    unwired, the content root unwritten, and `cloud_setup.py` still exiting 0 — a
    container behaviourally indistinguishable from a healthy one until an
    agent notices a hook that never fired.

    The keys are written from `CLONES`, whose destinations this process CHOSE.
    That is why this is a seeding step and not a `COORDINATOR_PLUGIN_ROOT_TRUSTED=1`
    export: the env-var opt-out masks an empty anchor (the guard's own
    diagnostics say so), while this makes the anchor correct. A container that
    later re-resolves either root reads the same value a session would.

    A re-used home that carries only the pre-rename root is migrated first
    (`_migrate_legacy_content_root`); this step never writes the old names.

    TWO KEYS, NOT ONE, for the coordinator clone. `repos.content_root` names where
    schemas, wikis and decision records are READ from.
    `plugin.mirrors.agent-coordinator.live_path` names the tree a session RUNS.
    On a workstation those are one directory and the
    distinction never surfaces; here they diverge, because what runs is the flat
    published mirror and the mirror publishes none of the authoring content. Writing
    the mirror path into the content key made every doctrine read resolve against a
    tree that does not carry it — silently, since an absent doctrine file under a
    mirror is the documented normal case and therefore reads as nothing being wrong.

    So the mirror is registered under the mirror key ALWAYS (that is the trust anchor
    the orchestrator needs, and the anchor `trusted_root_guard` resolves for it), and
    `repos.content_root` is pointed at a mounted authoring tree when one is present,
    detected by the `.coordinator-dev-repo` sentinel. With no authoring tree mounted
    — the pure-consumer container, a supported shape — `repos.content_root` keeps
    naming the mirror: a demoted-but-present anchor beats an empty
    one, and the mirror is the only coordinator content that box has.

    Nothing here changes what the session RUNS. The marketplace registration in
    `settings.json` names the mirror path literally and is not read from either key.

    Every key is attempted; per-key verdicts land on `report.machine_local_keys`
    beside the retrieval half's. The step RAISES when a key the orchestrator
    needs did not land, because a silent skip here is exactly the failure this
    function exists to end.
    """
    _migrate_legacy_content_root(report)
    argv = _machine_local_argv()
    failures: list[str] = []

    def _write(key: str, value: str, *, fatal: bool) -> None:
        result = subprocess.run(
            [*argv, "set", key, value],
            capture_output=True,
            text=True,
            timeout=ML_SPAWN_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0:
            report.machine_local_keys[key] = (
                f"failed (exit {result.returncode}): {result.stderr.strip()}"
            )
            if fatal:
                failures.append(f"{key} (exit {result.returncode})")
            return

        # `set` exiting 0 is not proof the value this process just wrote is the
        # value a SESSION will resolve for this key — the write and the read a
        # session performs (`machine-local get`) are two different code paths,
        # and a settings-home mismatch or an autodiscovery rung shadowing the
        # fresh write would otherwise land here as a silent pass while the
        # session reads something else entirely. Read the key back through the
        # exact same CLI a session uses, and treat a mismatch as the write
        # having failed — this is the failure this container hit: the report
        # recorded one path while the registry a session reads held another.
        verify = subprocess.run(
            [*argv, "get", key],
            capture_output=True,
            text=True,
            timeout=ML_SPAWN_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        read_back = verify.stdout.strip() if verify.returncode == 0 else None
        if read_back != value:
            report.machine_local_keys[key] = (
                f"failed: wrote {value!r} but a session's own read-back "
                f"resolved {read_back!r} (get exit {verify.returncode}) -- "
                "the write and the session's read diverged"
            )
            if fatal:
                failures.append(f"{key} (read-back mismatch)")
            return

        report.machine_local_keys[key] = value

    targets: dict[str, tuple[str, bool]] = {}
    for clone_name, key in TRUST_ANCHOR_KEYS.items():
        root = CLONES[clone_name]["dest"]
        if not Path(root).is_dir():
            report.machine_local_keys[key] = f"skipped: {clone_name} clone absent at {root}"
            failures.append(f"{key} ({clone_name} clone absent)")
            continue
        targets[key] = (root, True)

    mirror_root = CLONES["coordinator-claude"]["dest"]
    if Path(mirror_root).is_dir():
        targets[PLUGIN_MIRROR_LIVE_PATH_KEY] = (mirror_root, True)

    # Recorded before the keys are written, because no arrangement of them can
    # substitute for the capability: a guard matching strict descendants only
    # refuses the flat mirror whichever key names it.
    if engine_guard_trusts_anchor_root_itself():
        report.engine_guard_anchor_root_trust = "honoured"
    else:
        report.engine_guard_anchor_root_trust = (
            "ABSENT: this container's engine clone matches registry trust anchors by "
            "strict descendant only, so the install orchestrator will refuse the flat "
            f"served mirror at {mirror_root} even though {CONTENT_ROOT_KEY} names it "
            "exactly. Not fixable by any key this script writes — the engine needs a "
            "guard carrying the anchor-root equality arm published to it."
        )

    authoring = locate_authoring_tree()
    if authoring is None:
        report.authoring_tree = None
    elif not engine_guard_honours_plugin_mirror_anchor():
        report.authoring_tree = (
            f"{authoring} (found, NOT registered: this container's engine clone has no "
            f"{PLUGIN_MIRROR_LIVE_PATH_KEY} trust anchor, so {CONTENT_ROOT_KEY} is left "
            "naming the served mirror — the mirror's last anchor on that engine)"
        )
    elif CONTENT_ROOT_KEY in targets:
        report.authoring_tree = str(authoring)
        targets[CONTENT_ROOT_KEY] = (str(authoring), True)

    for key, (value, fatal) in targets.items():
        _write(key, value, fatal=fatal)

    if failures:
        raise RuntimeError(
            "trust anchor keys not registered: "
            + ", ".join(failures)
            + " — the install orchestrator will refuse its own plugin root"
        )


def pin_session_path(report: Report) -> None:
    """Pin the composed PATH into `settings.json`'s `env` block.

    The cloud dialog's env-var box REPLACES PATH, expands nothing, and is an
    operator must-remember. A box left carrying its template placeholder
    (the npm-global-bin-dir-colon-PATH placeholder) is stored verbatim, so a session starts with
    no real directory on PATH: `python3` stops resolving, every coordinator hook
    fails open, and the session still boots and still loads its plugin. The
    running session's PATH is not observable from here (the box does not reach
    this process), so this does not detect the broken value — it makes the box
    unable to be the only rung that decides.

    `settings.json`'s `env` is the one PATH rung this script can reach, and it
    is the same surface the auto-compact window is pinned through for the same
    stated reason: discharging an operator must-remember is what this script is
    for. `resolve_session_path` composes the value off the image (image default
    plus the directories the session-critical binaries actually live in); this
    writes it. Recorded on `report.session_path_pin`, NOT on `report.session_path`,
    which `_record_session_surfaces_best_effort` re-derives afterwards and would
    overwrite.

    Merge, never clobber — same read-patch-replace as `register_plugin_settings`.
    """
    resolve_session_path(report)
    value = (report.session_path or {}).get("env_box_value")
    settings_path = _claude_home() / "settings.json"
    if not value:
        report.session_path_pin = {
            "settings_path": str(settings_path),
            "pinned": False,
            "value": None,
            "reason": "no PATH value could be composed off this image",
        }
        raise RuntimeError("no PATH value could be composed off this image")

    settings_path.parent.mkdir(parents=True, exist_ok=True)
    if settings_path.exists():
        try:
            settings = json.loads(settings_path.read_text())
        except Exception as e:
            raise ValueError(f"existing settings.json is not valid JSON: {e}") from e
    else:
        settings = {}
    settings.setdefault("env", {})["PATH"] = value
    _atomic_write_json(settings_path, settings)

    # Read back off disk, not asserted from the dict just written — the same
    # rule `verify_plugin_settings` exists to enforce.
    landed = None
    readback_error = None
    try:
        landed = json.loads(settings_path.read_text(encoding="utf-8")).get("env", {}).get("PATH")
    except Exception as exc:  # noqa: BLE001 - a read-back failure is a recorded verdict
        readback_error = repr(exc)
    report.session_path_pin = {
        "settings_path": str(settings_path),
        "pinned": landed == value,
        "value": value,
        "on_disk": landed,
        **({"readback_error": readback_error} if readback_error else {}),
    }


def assert_hook_plane_armed(report: Report) -> None:
    """Assert, against disk, that a session launched here will actually run hooks.

    The class of failure this closes: three surfaces fail open in the same
    direction — the install orchestrator's probes degrade to `skip`, the
    autofire hooks' bootstrap treats a missing script as silence rather than
    error, and this script exits 0 whatever its verdicts. Composed, a container
    that wired NOTHING behaves identically to one that wired everything, right
    up until an agent notices a ceremony running with no engine-minted run-id.
    Nothing gated on that. This does.

    Two facts, all read off disk:

    - At least one hook-delivery surface the runtime consults registers hooks:
      `settings.json`'s own `hooks` block, OR the coordinator plugin's
      `hooks/hooks.json` (see `hook_plane_verdict.plugin_hook_delivery`). The plugin surface is
      not a fallback, it is the NORMAL case (claude-klabauter#28). Double-fired
      entries are `drop_double_fired_settings_hooks`'s job, run after every
      writer and just before this; it either removes them or raises, so this
      assert does not re-detect them.
    - The content root resolves through at least one rung the no-launcher fences
      read. At least one, deliberately NOT all: the registry key and the
      pointer files are alternative targets, so requiring every one would encode
      a clobber. Each rung's outcome is recorded so a reader sees which one
      answered.

    RAISES on either failure, so the verdict surface names it and a session
    reads it as context. There is nothing this script can do to repair a hook
    plane the orchestrator did not wire; being loud is the whole remit.
    """
    hook_plane = _hook_plane_module()
    report.hook_plane = hook_plane.derive_hook_plane(
        claude_home=_claude_home(),
        plugin_root=Path(CLONES["coordinator-claude"]["dest"]),
        settings_home=os.environ.get("COORDINATOR_SETTINGS_HOME"),
    )
    problems = hook_plane.hook_plane_problems(report.hook_plane)
    dark = _dark_hook_port(report)
    if dark:
        problems.append(dark)
    report.hook_plane["armed"] = not problems
    if problems:
        raise RuntimeError("; ".join(problems))


def _dark_hook_port(report: Report) -> str | None:
    """The reason the registered `type: http` hooks have no listener, or None.

    `listening` None (no http registration, or the probe never ran) is not dark.
    """
    transport = report.hook_transport or {}
    if transport.get("listening") is False:
        return f"hook port {transport.get('port')} accepts no connection: registered http hooks reach nothing"
    return None


_ELF_MAGIC = b"\x7fELF"
_WARM_DISCOVERY_FILENAME = "warm-http.json"
_PING_TIMEOUT_S = 15
_PORT_PROBE_TIMEOUT_S = 0.25


def _is_elf(path: str) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(4) == _ELF_MAGIC
    except OSError:
        return False


def _children_cpu_ms() -> float:
    """User+system CPU of waited-for children, in ms (process time, never wall clock)."""
    times = os.times()
    return (times.children_user + times.children_system) * 1000.0


def _timed_ping(launcher: str) -> tuple[float, bool]:
    """Run `<launcher> ping '{}'` once; return (child process ms, exited 0)."""
    before = _children_cpu_ms()
    ok = False
    try:
        result = subprocess.run(
            [launcher, "ping", "{}"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=_PING_TIMEOUT_S,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        ok = result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        pass
    return round(_children_cpu_ms() - before, 1), ok


def _warm_discovery_record(engine_root: str) -> dict | None:
    """The warm listener's discovery record, read off disk.

    Path derivation mirrors `warm.breadcrumb.svc_dir` (sha1 of the resolved
    clone root, first 16 hex, under the runtime base) and must agree with it:
    this script runs before the engine is importable. A mismatch reads as "not
    running", never as running.
    """
    import hashlib

    base = (
        os.environ.get("COORDINATOR_WARM_RUNTIME_BASE", "").strip()
        or os.environ.get("LOCALAPPDATA")
        or str(Path.home() / ".cache")
    )
    clone_hash = hashlib.sha1(str(Path(engine_root).resolve()).encode("utf-8")).hexdigest()[:16]
    path = Path(base) / "coordinator" / "warm" / clone_hash / _WARM_DISCOVERY_FILENAME
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _pid_alive(pid: object) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        # Trap: on Windows os.kill(pid, 0) sends CTRL_C_EVENT, killing a console group.
        import ctypes
        import ctypes.wintypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.wintypes.DWORD()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _http_hook_urls(node: object) -> list[str]:
    """Every `url` of a `type: http` hook anywhere under a hooks block."""
    urls: list[str] = []
    if isinstance(node, dict):
        if node.get("type") == "http" and isinstance(node.get("url"), str):
            urls.append(node["url"])
        for value in node.values():
            urls.extend(_http_hook_urls(value))
    elif isinstance(node, list):
        for value in node:
            urls.extend(_http_hook_urls(value))
    return urls


def _probe_hook_transport() -> dict:
    """Registered `type: http` hook count, their port, and whether it accepts a
    TCP connect within `_PORT_PROBE_TIMEOUT_S`. `listening` is None when no
    http hook is registered or the registrations name more than one port."""
    import socket
    from urllib.parse import urlparse

    targets = [
        Path(CLONES["coordinator-claude"]["dest"]).joinpath(*_hook_plane_module().PLUGIN_HOOKS_REL),
        _claude_home() / "settings.json",
    ]
    urls: list[str] = []
    for path in targets:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        urls.extend(_http_hook_urls(data.get("hooks") if isinstance(data, dict) else None))
    endpoints = set()
    for url in urls:
        parsed = urlparse(url)
        if parsed.hostname and parsed.port:
            endpoints.add((parsed.hostname, parsed.port))
    transport: dict = {"registrations": len(urls), "port": None, "listening": None}
    if len(endpoints) != 1:
        if endpoints:
            transport["ports"] = sorted(port for _, port in endpoints)
        return transport
    host, port = next(iter(endpoints))
    transport["port"] = port
    try:
        with socket.create_connection((host, port), timeout=_PORT_PROBE_TIMEOUT_S):
            transport["listening"] = True
    except OSError:
        transport["listening"] = False
    return transport


def record_warm_engine_verdict(report: Report) -> None:
    """Record whether the engine's launchers are native and on the session PATH,
    what a cold and a warm `ping` cost, and whether the hook port is listening.

    Fills `Report.door_launchers`, `Report.warm_engine`, `Report.hook_transport`
    (key contracts on those fields). Resolution runs against the pinned PATH
    value, the one a session gets. `running`/`discovery_pid` come from the
    discovery record, never from the ping. `ping_spawns` counts the processes
    this step launches (one per ping); descendants are not counted.

    Never raises on a measured fact: what failed is listed in
    `warm_engine["problems"]` and `fail_on_warm_engine_problems` turns it into a
    red step. Never starts or stops an engine beyond the spawn-on-miss the
    first ping may trigger.
    """
    settings_bin = Path(_engine_env()["COORDINATOR_SETTINGS_HOME"]) / "bin"
    path_value = (report.session_path_pin or {}).get("value") or (
        report.session_path or {}
    ).get("env_box_value") or ""
    entries = [e for e in path_value.split(os.pathsep) if e]

    names: list[str] = []
    try:
        manifest = json.loads((settings_bin / "_native-forwarder-manifest.json").read_text(encoding="utf-8"))
        names = [n for n in manifest.get("names", ()) if isinstance(n, str)] if isinstance(manifest, dict) else []
    except (OSError, ValueError):
        pass
    resolved: dict[str, str] = {}
    elf_count = 0
    shims = 0
    for name in names:
        found = shutil.which(name, path=path_value)
        if found is None:
            continue
        resolved[name] = found
        if _is_elf(found):
            elf_count += 1
        else:
            shims += 1
    launcher = shutil.which(PATH_PROBE_CLI, path=path_value)
    report.door_launchers = {
        "bin_dir": str(settings_bin),
        "on_session_path": str(settings_bin) in entries,
        "resolved": resolved,
        "native_elf": bool(launcher and _is_elf(launcher)),
        "image_count": elf_count,
        "eligible_count": len(names),
        "python_shims_remaining": shims,
    }

    warm: dict = {
        "measured_in": "setup-session",
        "running": False,
        "discovery_pid": None,
        "ping_cold_process_ms": None,
        "ping_warm_process_ms": None,
        "ping_spawns": 0,
        "survives_snapshot": False,
        "restored_session_rule": "warm from the 2nd engine call via spawn-on-miss",
    }
    report.warm_engine = warm
    pings_ok = False
    if launcher:
        cold_ms, cold_ok = _timed_ping(launcher)
        warm_ms, warm_ok = _timed_ping(launcher)
        warm.update(ping_cold_process_ms=cold_ms, ping_warm_process_ms=warm_ms, ping_spawns=2)
        pings_ok = cold_ok and warm_ok
    record = _warm_discovery_record(_engine_env()["COORDINATOR_ENGINE_ROOT"])
    if record is not None:
        warm["discovery_pid"] = record.get("pid") if isinstance(record.get("pid"), int) else None
        warm["running"] = _pid_alive(record.get("pid"))
    report.hook_transport = _probe_hook_transport()

    problems: list[str] = []
    if not names:
        problems.append("no native-forwarder manifest names under " + str(settings_bin))
    if not launcher:
        problems.append(f"`{PATH_PROBE_CLI}` does not resolve on the pinned PATH")
    elif not report.door_launchers["native_elf"]:
        problems.append(f"`{PATH_PROBE_CLI}` resolves to a non-ELF launcher: {launcher}")
    if shims:
        problems.append(f"{shims} launcher(s) on the pinned PATH are not native images")
    if launcher and not pings_ok:
        problems.append("`ping` exited non-zero or timed out")
    dark = _dark_hook_port(report)
    if dark:
        problems.append(dark)
    warm["problems"] = problems


def fail_on_warm_engine_problems(report: Report) -> None:
    """Raise when `record_warm_engine_verdict` listed problems, so `run_step` records red."""
    problems = (report.warm_engine or {}).get("problems") or []
    if problems:
        raise RuntimeError("; ".join(problems))


_HOOK_PLANE_MODULE_REL = Path("coordinator_core") / "install" / "hook_plane_verdict.py"
_hook_plane_cache: list = []


def _hook_plane_module():
    """The shared `coordinator_core/install/hook_plane_verdict.py`, loaded once by
    file path (this script runs with no engine installed, so it cannot import it).

    Probes this script's own checkout first, then the klabauter clone. Own tree
    first because the module and this script must come from the same tree: the
    published mirror rewrites names both read (the pointer basename among them),
    so a dev-tree script paired with the clone's module checks a file the script
    never wrote. Piped from `curl`, this script has no tree and the clone answers.
    Raises RuntimeError naming both paths when neither exists.
    """
    if _hook_plane_cache:
        return _hook_plane_cache[0]
    import importlib.util

    candidates = [
        Path(__file__).resolve().parent.parent / _HOOK_PLANE_MODULE_REL,
        Path(CLONES["klabauter"]["dest"]) / _HOOK_PLANE_MODULE_REL,
    ]
    for path in candidates:
        if not path.is_file():
            continue
        spec = importlib.util.spec_from_file_location("_cloud_setup_hook_plane_verdict", path)
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _hook_plane_cache.append(module)
        return module
    raise RuntimeError("hook_plane_verdict.py not found at " + " or ".join(str(p) for p in candidates))


def drop_double_fired_settings_hooks(report: Report) -> None:
    """Remove from `settings.json` every hook the coordinator plugin already
    delivers on the same event, so no hook fires twice.

    How a container gets here: the engine's `gen_settings_hooks.generate` writes
    `settings.json` hooks only when plugin-side delivery is NOT verified live at
    the moment it runs, and never removes a block it wrote earlier. Plugin
    delivery can become live after that — `register_live_plugin_record` runs
    after the orchestrator — and the stale block then doubles every hook it
    names: two guard verdicts, two SessionStart injections, two writes of every
    side effect.

    Removes only when the plugin is verified armed (`plugin_hook_delivery`),
    so a removed entry is always still delivered — never the last copy. Only
    exact duplicates go; every other entry, group, field and event is kept in
    the same walk, and a `hooks` block emptied by the removal is dropped.
    Runs once, after every writer has finished, immediately before
    `assert_hook_plane_armed`. A failed write raises, which `run_step` records.
    """
    settings_path = _claude_home() / "settings.json"
    try:
        settings = json.loads(settings_path.read_text())
    except FileNotFoundError:
        report.hook_dedupe = {"settings_path": str(settings_path), "removed": []}
        return
    if not isinstance(settings, dict):
        raise ValueError(f"{settings_path} is not a JSON object")
    hook_plane = _hook_plane_module()
    plugin = hook_plane.plugin_hook_delivery(
        settings,
        claude_home=_claude_home(),
        plugin_root=Path(CLONES["coordinator-claude"]["dest"]),
    )
    delivered: dict[str, set[str]] = plugin.pop("_delivered", {})
    removed: list[str] = []
    if plugin["armed"] and isinstance(settings.get("hooks"), dict):
        kept_events: dict = {}
        for event, groups in settings["hooks"].items():
            kept_groups = []
            for group in groups if isinstance(groups, list) else []:
                if not isinstance(group, dict):
                    kept_groups.append(group)
                    continue
                kept_hooks = []
                for hook in group.get("hooks", []):
                    ids = hook_plane.hook_identities(hook) if isinstance(hook, dict) else set()
                    if ids and ids <= delivered.get(event, set()):
                        removed.append(f"{event}: {', '.join(sorted(ids))}")
                        continue
                    kept_hooks.append(hook)
                if kept_hooks:
                    kept_groups.append({**group, "hooks": kept_hooks})
            if kept_groups:
                kept_events[event] = kept_groups
        if removed:
            if kept_events:
                settings["hooks"] = kept_events
            else:
                del settings["hooks"]
    report.hook_dedupe = {"settings_path": str(settings_path), "removed": removed}
    if not removed:
        return
    _atomic_write_json(settings_path, settings)
    _safe_print(f"[cloud_setup] removed {len(removed)} double-fired hook(s) from {settings_path}")


def run_agent_klabauter_setup(report: Report) -> None:
    """Run scripts/setup.py, passing the container opt-in.

    Argv: --i-am-agent (suppress prompts), --coordinator-root <CLONES coordinator-claude
    dest>, --i-assert-no-other-consumer (the container opt-in; cloud_setup.py is the only
    caller permitted to pass it). The test extra is NOT installed at boot: a cloud boot
    stays light, and setup.py's always-on test-tooling check prints the missing plugins
    and the one install command, so the first agent to run tests is told what to add.
    No PIP_BREAK_SYSTEM_PACKAGES or any pip env var is set — the flag rides in argv only.
    """
    agent_klabauter_root = Path(CLONES["klabauter"]["dest"])
    setup_py = agent_klabauter_root / "scripts" / "setup.py"
    coordinator_root = CLONES["coordinator-claude"]["dest"]
    argv = [
        "python3",
        str(setup_py),
        "--i-am-agent",
        "--coordinator-root",
        coordinator_root,
        "--i-assert-no-other-consumer",
    ]
    # `container_optin_requested` and `setup_exit_code` are two separate
    # first-hand facts, never conflated into one: this process knows it PASSED
    # --i-assert-no-other-consumer regardless of what setup.py does with it,
    # but does NOT know whether setup.py's own host-precondition gate actually
    # honoured the opt-in. `setup_exit_code` is captured on every path (not
    # just failure) so a later reader can see exit 96 (PEP-668 refusal —
    # the precise "was the carve-out honoured?" case) versus exit 0. Even
    # so, exit 0 alone cannot distinguish "opt-in honoured, guarded candidate
    # found" from "ordinary install, opt-in never exercised" -- setup.py
    # surfaces no distinct channel for that without scanning stdout for a
    # marker string. The report can prove REFUSAL was avoided, not that the
    # carve-out was exercised.
    report.container_optin_requested = True
    # stderr is FOLDED INTO stdout, for the same reason `run_rag_install` folds
    # it: the raise below is what reaches the durable JSON report, and
    # interpolating stderr alone discards the evidence on exactly the runs that
    # need it. Exit 94 is the case that proves it -- that code means a
    # hard-severity health probe reported `fail`, and WHICH probe is printed by
    # `run_health_probe`'s per-probe loop on STDOUT. Captured beside stderr,
    # that loop's output went only to a console nobody reads on a snapshotted
    # VM, so the report recorded a 94 whose cause was absent from it: a verdict
    # naming no defect, which reads as an unattributable installer failure. The
    # combined stream keeps cause and exit code in the same record.
    result = subprocess.run(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=300,
        # stdin is CLOSED BY CONSTRUCTION, not assumed. setup.py's
        # `_offer_homebrew_removal` docstring is explicit that the offer still
        # fires under --i-am-agent and declines only via "--i-am-agent's
        # typically-closed stdin". Typically is not a guarantee: inherit a tty
        # here and `input()` blocks forever, inside a setup script with a
        # ~5-minute budget and no console anyone can answer from. DEVNULL
        # raises EOFError, the closed case raises RuntimeError, and setup.py
        # now catches both — so the decline is constructed rather than lucky.
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    # Printed on both success and failure, consistent with
    # run_coordinator_install_trampoline: this is a one-shot snapshotted VM
    # with the JSON report as the only other durable artifact, so a
    # successful run's setup.py progress output (interpreter chosen, dep path
    # taken, container opt-in honoured or not) would otherwise be visible only
    # when the run fails.
    print(result.stdout, end="")
    report.setup_exit_code = result.returncode
    if result.returncode != 0:
        # Inlined the former
        # `_output_tail` helper (single call site). The report stores
        # `step.detail` untruncated, but a whole install log per failed step
        # would bury the verdict it exists to deliver, so the raise carries
        # only the last 40 lines, marked when truncated.
        all_lines = (result.stdout or "").rstrip().splitlines()
        tail_lines = all_lines if len(all_lines) <= 40 else ["... (earlier output omitted)", *all_lines[-40:]]
        kept: dict = {}
        _keep_failed_output(SETUP_OUTPUT_LOG, result.stdout, kept)
        raise RuntimeError(
            f"scripts/setup.py exited {result.returncode} (full output: {kept['output_log']})"
            + _hard_probe_failure_summary(result.stdout)
            + "\n--- combined output (tail) ---\n"
            + "\n".join(tail_lines)
        )


def _hard_probe_failure_summary(output: str) -> str:
    """Name the hard-severity probes that reported `fail`, for the FIRST line of
    the raise.

    Exit 94 means a hard-severity post-install health probe failed, and which
    one is the only part of that verdict anyone can act on. It reaches here
    because this process runs `setup.py --i-am-agent`, under which
    `run_health_probe` emits the probe suite as raw NDJSON rather than a human
    summary -- so the failing probe is machine-readable at exactly the moment
    the report is being written, and reconstructing it later is impossible: the
    container is snapshotted and the probe is not re-runnable against the state
    that produced the verdict.

    Front-loaded rather than left in the tail because the session-facing rule
    surface (`_verdict_body`) quotes a step's FIRST detail line, capped -- a
    verdict reading only "exited 94" names no defect and reads as an
    unattributable installer failure.

    Silent by design when the output carries no such row: this is an additive
    annotation on a failure that is already being raised, never itself a
    verdict. `inconclusive` is deliberately not collected -- `run_health_probe`
    treats it as "could not measure", not as a broken install, and repeating
    that here would contradict the exit code it is annotating.
    """
    failed: list[str] = []
    for line in (output or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if not isinstance(row, dict):
            continue
        if row.get("severity") == "hard" and row.get("status") == "fail":
            failed.append(str(row.get("name") or "<unnamed probe>"))
    if not failed:
        return ""
    return " — hard health probe(s) failed: " + ", ".join(failed)


def _claude_home() -> Path:
    """Resolve the VM's own `.claude` directory: `CLAUDE_HOME` first, then
    `HOME`, then the platform home directory (`expanduser("~")`).

    This is NOT the same resolution order as
    `coordinator_core/hooks/platform_localize.py :: resolve_registry_paths`,
    which never reads `HOME` directly (it goes straight from `CLAUDE_HOME` to
    `expanduser("~")`, which only consults `HOME` internally on POSIX, not on
    Windows). The explicit `HOME` step here is a deliberate, real behavioural
    difference, kept because this module targets a cloud VM where `HOME` is
    set by the environment before this script runs (fact 2's env-var block
    is this process' own, not the shell's) -- naming `HOME` explicitly makes
    that resolution readable without knowing `expanduser`'s
    platform-conditional internals.

    `CLAUDE_HOME` names the PARENT of `.claude` and this function appends that
    segment itself, matching `platform_localize`'s contract. A `CLAUDE_HOME`
    that already ends in `.claude` is therefore a misconfiguration, and is
    refused rather than resolved: silently writing to `<...>/.claude/.claude/`
    would put the plugin registration and the doctrine somewhere no session
    reads, while every step still reported OK.

    This refusal is a second spelling of a rule whose canonical home is
    `coordinator_core/hooks/platform_localize.py :: reject_doubled_claude_home`
    (four importers on current HEAD). It is re-implemented here, not imported,
    because this script is dependency-free by design (see module docstring):
    it runs on a bare cloud VM BEFORE `coordinator_core` is cloned or
    installed, so importing from it is not available at the point this
    function runs. If the shared rule's shape or message changes, check here
    too.

    # The refusal only has
    # standing to judge CLAUDE_HOME. HOME and expanduser("~") are values this
    # process's operator never set and never chose to misconfigure; a VM whose
    # real home legitimately ends in .claude must resolve, not be refused with
    # a message blaming a variable that may never have been set. Only the
    # CLAUDE_HOME source is checked, and only CLAUDE_HOME's own value is
    # compared -- so the raised message can only ever be true.
    """
    claude_home_env = os.environ.get("CLAUDE_HOME")
    if claude_home_env:
        # Compared case-insensitively: a `.Claude` spelling must not slip past
        # this on a case-insensitive filesystem. An EMPTY CLAUDE_HOME is unset,
        # not a misconfiguration -- falling through to HOME is what the earlier
        # `or` chain did, and treating "" as a chosen value would resolve the
        # whole install to a relative `.claude` directory.
        if Path(claude_home_env).name.lower() == ".claude":
            raise ValueError(
                f"CLAUDE_HOME names the parent of .claude, but is {claude_home_env!r} -- "
                "point it at the home directory, not at .claude itself"
            )
        base = claude_home_env
    else:
        # `Path.home()` alone ignores `HOME` on Windows (it reads
        # `USERPROFILE`), contradicting the docstring's stated resolution
        # order. Read `HOME` explicitly first, falling through to
        # `Path.home()` only when unset, so the order is CLAUDE_HOME -> HOME
        # -> platform home on every platform, not just POSIX.
        base = os.environ.get("HOME") or Path.home()
    return Path(base) / ".claude"


def _coordinator_plugin_identity() -> "tuple[str, list[str]]":
    """`(marketplace name, [<plugin>@<marketplace>, ...])` as the coordinator
    clone's own marketplace manifest declares them.

    invariant: the harness resolves an `enabledPlugins` key against the name the
    manifest declares, never the clone's directory name, so no caller spells
    either half as a literal. A clone with no manifest yet answers the published
    names; a manifest that is there but unreadable, or names no marketplace or
    no plugin, raises.
    """
    manifest = Path(CLONES["coordinator-claude"]["dest"]).joinpath(
        *_hook_plane_module().MARKETPLACE_MANIFEST_REL
    )
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {"name": "agent-coordinator", "plugins": [{"name": "coordinator"}]}
    name = data.get("name") if isinstance(data, dict) else None
    entries = data.get("plugins") if isinstance(data, dict) else None
    plugins = [
        entry["name"]
        for entry in entries or []
        if isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry["name"]
    ]
    if not isinstance(name, str) or not name or not plugins:
        raise ValueError(f"{manifest} declares no usable marketplace name or plugin")
    return name, [f"{plugin}@{name}" for plugin in plugins]


def _marketplaces_at(settings: dict, path: str) -> "list[str]":
    """Names `settings` registers as a directory marketplace at `path`."""
    registered = settings.get("extraKnownMarketplaces")
    return [
        name
        for name, spec in (registered if isinstance(registered, dict) else {}).items()
        if isinstance(spec, dict)
        and isinstance(spec.get("source"), dict)
        and spec["source"].get("path") == path
    ]


def register_plugin_settings() -> None:
    """Write `$CLAUDE_HOME/settings.json` (or `$HOME/.claude/settings.json`)
    so the coordinator plugin is registered before Claude Code launches in
    this cloud VM.

    The marketplace name and each `enabledPlugins` key come from the clone's
    marketplace manifest (`_coordinator_plugin_identity`). A registration of
    the same clone under any other name is removed with the keys enabled
    against it: it names nothing the harness can resolve.

    Modelled on coordinator-content-repo's `coordinator/templates/cloud-env/setup.sh`
    phase 3 (lines 125-161): a `directory` marketplace source pointing at the
    already-cloned `coordinator-claude` checkout, plus `enabledPlugins`, plus
    `env.COORDINATOR_PROBE_CANARY`, plus the engine root and settings home the
    install used (`_engine_env`).

    THE CANARY IS NOT OPTIONAL AND IS NOT A DoE-SIDE CONCERN. Without it,
    EVERY Bash call in the cloud session is denied for that session's whole
    life. `coordinator_core/warm/hook_http.py :: OVERRIDE_CANARY_ENV` sends
    `${COORDINATOR_PROBE_CANARY}` interpolated into the
    `X-Coordinator-Env-Canary` header, and its own docstring calls it "a var
    the launcher always exports non-empty" -- an empty canary beside a
    declared channel is read as a setting-level VETO and disarms the channel.
    A cloud session has no launcher, so nothing exports it and the veto fires
    on a session that never vetoed anything. Seeding it here is the recovery
    the forwarder's own deny text prescribes, applied at provision time so no
    session has to.

    ALSO PINS THE AUTO-COMPACT WINDOW, through both rungs the binary resolves
    it from. See `CLOUD_AUTO_COMPACT_WINDOW_TOKENS` for the value and why cloud
    wants an earlier cut than a desktop does. Both writes derive from that one
    constant: `env.CLAUDE_CODE_AUTO_COMPACT_WINDOW` (the highest-precedence
    rung, which nothing resolved later can outrank) and the top-level
    `autoCompactWindow` setting (what `/autocompact` and the context UI read
    back). Writing it HERE rather than into the cloud dialog's env-var box is
    the point: the box is an operator must-remember, and discharging those is
    what this script is for.

    Merge, never clobber: an existing `settings.json` is read and patched.
    Unparseable existing JSON is a recorded step FAILURE (raised so `run_step`
    catches it), never a reason to overwrite the file.
    """
    claude_home = _claude_home()
    claude_home.mkdir(parents=True, exist_ok=True)
    settings_path = claude_home / "settings.json"

    if settings_path.exists():
        try:
            settings = json.loads(settings_path.read_text())
        except Exception as e:
            raise ValueError(f"existing settings.json is not valid JSON: {e}") from e
    else:
        settings = {}

    marketplace_path = CLONES["coordinator-claude"]["dest"]
    marketplace_name, plugin_keys = _coordinator_plugin_identity()
    marketplaces = settings.setdefault("extraKnownMarketplaces", {})
    enabled = settings.setdefault("enabledPlugins", {})
    for stale in _marketplaces_at(settings, marketplace_path):
        if stale == marketplace_name:
            continue
        del marketplaces[stale]
        for key in [key for key in enabled if key.rsplit("@", 1)[-1] == stale]:
            del enabled[key]
    marketplaces[marketplace_name] = {
        "source": {"source": "directory", "path": marketplace_path}
    }
    for key in plugin_keys:
        enabled[key] = True
    env_block = settings.setdefault("env", {})
    env_block["COORDINATOR_PROBE_CANARY"] = "1"
    # The install lands in a non-default settings home, and this process' own
    # env dies with it. Unpinned, a session resolves ~/.agent-coordinator-settings,
    # finds no launchers, and every fail-open hook (mise/pickup autofire) silently
    # no-ops (claude-klabauter#15).
    env_block.update(_engine_env())
    env_block[AGENT_TYPE_HOST_ENV] = AGENT_TYPE_HOST_VALUE
    # Assigned, not defaulted: a stale value from an earlier run (or from an
    # image that seeded a different one) must be brought to the value this
    # script determined, or a re-run would report a window it is not pinning.
    env_block[AUTO_COMPACT_WINDOW_ENV] = str(CLOUD_AUTO_COMPACT_WINDOW_TOKENS)
    settings[AUTO_COMPACT_WINDOW_SETTING] = CLOUD_AUTO_COMPACT_WINDOW_TOKENS

    _atomic_write_json(settings_path, settings)

    known_mp_path = claude_home / "plugins" / "known_marketplaces.json"
    if known_mp_path.is_file() and marketplace_name != "coordinator-claude":
        try:
            km = json.loads(known_mp_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            km = None
        if isinstance(km, dict) and "coordinator-claude" in km:
            old_entry = km.pop("coordinator-claude")
            if marketplace_name not in km and isinstance(old_entry, dict):
                km[marketplace_name] = old_entry
            _atomic_write_json(known_mp_path, km)


#: The coordinator plugin's settings-env checker, relative to its clone. Its
#: `_SPEC` is the executable form of the settings manifest's env table (DoE pins
#: the two together), so running it keeps the cloud on that single source: a new
#: all-machines row reaches cloud with no change here.
def _settings_env_module():
    """`coordinator_core.install.settings_env`, imported lazily: this module is
    stdlib-only and the klabauter clone is not otherwise on `sys.path`."""
    try:
        from coordinator_core.install import settings_env
    except ImportError:
        sys.path.insert(0, str(Path(CLONES["klabauter"]["dest"])))
        from coordinator_core.install import settings_env

    return settings_env


SETTINGS_ENV_CHECKER_REL = ("bin", "check-settings-env.py")


def apply_settings_manifest_env(report: Report) -> None:
    """Apply the settings manifest's all-machines env values to the
    `settings.json` this run wrote, and record the checker's verdict.

    `--apply` writes only `all_machines` rows, so a machine-specific row is
    reported, never forced. Any finding left after the apply pass raises, and
    `run_step` carries it to the session verdict rule.
    """
    mod = _settings_env_module()
    try:
        report.settings_env = mod.apply_settings_env(
            Path(CLONES["coordinator-claude"]["dest"]), _claude_home() / "settings.json"
        )
    except mod.SettingsEnvError as exc:
        report.settings_env = exc.record
        raise


def verify_plugin_settings(report: Report) -> None:
    """Read `settings.json` back off disk and record onto `report.plugin_settings`
    what a session launched in this VM will actually see -- never the values
    `register_plugin_settings` just wrote in memory, which is the failure mode
    this half exists to prevent (a write that silently no-ops would otherwise
    still report success).

    The marketplace and plugin keys it looks for are the manifest's
    (`_coordinator_plugin_identity`), the same derivation the write used.
    Raises after recording when the manifest cannot be read, the marketplace is
    not registered under its declared name, or a declared plugin is not
    enabled: `run_step` carries that to the session verdict.
    """
    settings_path = _claude_home() / "settings.json"
    result = {
        "settings_path": str(settings_path),
        "marketplace_name": None,
        "plugin_keys": [],
        "marketplace_registered": False,
        "marketplace_path": None,
        "plugin_enabled": False,
        "probe_canary_seeded": False,
        "auto_compact_window_env": None,
        "auto_compact_window_setting": None,
    }
    try:
        settings = json.loads(settings_path.read_text())
    except Exception:
        report.plugin_settings = result
        return

    identity_error = None
    try:
        marketplace_name, plugin_keys = _coordinator_plugin_identity()
    except Exception as exc:  # noqa: BLE001 - recorded, then raised below
        marketplace_name, plugin_keys = None, []
        identity_error = f"{type(exc).__name__}: {exc}"
        result["identity_error"] = identity_error
    result["marketplace_name"] = marketplace_name
    result["plugin_keys"] = plugin_keys
    marketplace = settings.get("extraKnownMarketplaces", {}).get(marketplace_name, {})
    marketplace_path = marketplace.get("source", {}).get("path")
    result["marketplace_registered"] = marketplace_path is not None
    result["marketplace_path"] = marketplace_path
    enabled = settings.get("enabledPlugins", {})
    result["plugin_enabled"] = bool(plugin_keys) and all(enabled.get(key) for key in plugin_keys)
    result["probe_canary_seeded"] = bool(settings.get("env", {}).get("COORDINATOR_PROBE_CANARY"))
    result["auto_compact_window_env"] = settings.get("env", {}).get(AUTO_COMPACT_WINDOW_ENV)
    result["auto_compact_window_setting"] = settings.get(AUTO_COMPACT_WINDOW_SETTING)
    report.plugin_settings = result
    # Recorded as its own top-level fact, not only as two settings-file
    # readings: the window is a determination this run made, and an operator
    # asking "what will this container compact at?" should not have to know
    # which rungs it was written through to find the answer.
    report.auto_compact = {
        "window_tokens": CLOUD_AUTO_COMPACT_WINDOW_TOKENS,
        "env_var": AUTO_COMPACT_WINDOW_ENV,
        "settings_key": AUTO_COMPACT_WINDOW_SETTING,
        "env_rung_on_disk": result["auto_compact_window_env"],
        "settings_rung_on_disk": result["auto_compact_window_setting"],
        # The runner injects CLAUDE_AUTOCOMPACT_PCT_OVERRIDE into the session's
        # environment, which this process cannot read (fact 2). The stacking is
        # stated, not measured: at the 80 the runner currently injects, the cut
        # lands at ~0.8 x the window.
        "pct_override_note": (
            "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE lowers the firing threshold within "
            "this window; it does not set the window. At 80 the cut is ~0.8x."
        ),
    }
    if identity_error or not (result["marketplace_registered"] and result["plugin_enabled"]):
        raise RuntimeError(
            "the coordinator plugin is not registered under the names its marketplace "
            f"manifest declares: {identity_error or result}"
        )


def register_live_plugin_record() -> None:
    """Seed `<claude_home>/plugins/installed_plugins.json` with a record whose
    ``installPath`` IS the coordinator clone.

    WHY THIS EXISTS, measured on a real cloud container (2026-09-17): a box
    whose only registration was `settings.json`'s marketplace + `enabledPlugins`
    came up with an installed record naming
    ``<claude_home>/plugins/cache/<marketplace>/<plugin>/<version>`` and a
    pinned ``gitCommitSha`` — a path that had never been created, under a
    ``plugins/cache`` tree that did not exist at all. `${CLAUDE_PLUGIN_ROOT}`
    therefore expanded to empty in every `hooks.json` entry and every
    coordinator hook died on a missing bootstrap, while `settings.json`, the
    marketplace record and this script's own verdicts all read healthy. The
    plugin's content was present and complete the whole time.

    The SHAPE is not invented here. `coordinator_core/install/live_plugin_
    registration.py` already established it for the desktop path — installPath
    at the clone, no ``gitCommitSha``, so nothing is copied and nothing can go
    stale — and this box's `project-rag@project-rag` record has exactly that
    shape and resolved correctly through the same launch that invented the
    broken coordinator one. What that module CANNOT do is help here: it repairs
    an existing record and reports ``absent`` when there is none, and at
    pre-boot there is none — the platform writes it later, at launch. So the
    correct move for the cloud entrypoint is to write the record FIRST, which
    is what this does.

    Re-implemented rather than imported, for `_claude_home`'s reason: this
    module is dependency-free by design and must not import `coordinator_core`.
    If that module's record shape changes, change it here too.

    Idempotent: an existing record already naming the clone with no pinned SHA
    is left alone; any other record for this key is repointed rather than
    appended beside, because two records for one key is how a stale path
    survives a fix. Other plugins' records are never touched.
    """
    plugin_root = Path(CLONES["coordinator-claude"]["dest"])
    hook_plane = _hook_plane_module()
    key = hook_plane.plugin_record_key(plugin_root)
    record_path = _claude_home().joinpath(*hook_plane.PLUGIN_RECORD_REL)

    data: dict = {}
    if record_path.exists():
        try:
            loaded = json.loads(record_path.read_text(encoding="utf-8"))
        except Exception as e:
            raise ValueError(f"existing installed_plugins.json is not valid JSON: {e}") from e
        if isinstance(loaded, dict):
            data = loaded
    data.setdefault("version", 2)
    plugins = data.get("plugins")
    if not isinstance(plugins, dict):
        plugins = {}
    data["plugins"] = plugins

    live = str(plugin_root)
    existing = plugins.get(key)
    records = [r for r in existing if isinstance(r, dict)] if isinstance(existing, list) else []
    if not records:
        records = [{"scope": "user"}]
    for record in records:
        record["installPath"] = live
        # Dropped, never rewritten: a SHA pins the record to a commit the
        # session is not running, which is a manifest that is a false witness.
        record.pop("gitCommitSha", None)
    plugins[key] = records

    record_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = record_path.with_name(record_path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(record_path)
    print(f"[cloud_setup] plugin record: {key} -> {live}")


def _resolve_marketplace_plugin_source(marketplace_path: Path, plugin_name: str) -> str | None:
    """The relative `source` string a directory marketplace's `plugin.json`-less
    root declares for `plugin_name`, or None when the marketplace manifest is
    unreadable, names no such plugin, or names it via a non-relative `source`
    (a `github`/`url` object — not this process's to resolve).

    `marketplace.json`'s plugin list entries carry `name` and `source`; only a
    plain relative-path `source` (e.g. ``"./plugin"``) is ever returned here.
    """
    try:
        data = json.loads(marketplace_path.read_text(encoding="utf-8"))
    except OSError:
        return None
    entries = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return None
    for candidate in entries:
        if isinstance(candidate, dict) and candidate.get("name") == plugin_name:
            source = candidate.get("source")
            return source if isinstance(source, str) and source else None
    return None


def _enabled_coordinator_plugin_keys() -> "list[str]":
    """Every `enabledPlugins` key `settings.json` turns on for the coordinator
    clone: the manifest's own keys, plus any key enabled against a marketplace
    name registered at the clone's path. Empty when nothing is readable."""
    clone = CLONES["coordinator-claude"]["dest"]
    try:
        settings = json.loads((_claude_home() / "settings.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - an unreadable settings file enables nothing
        return []
    if not isinstance(settings, dict):
        return []
    enabled = settings.get("enabledPlugins")
    enabled = enabled if isinstance(enabled, dict) else {}
    names = set(_marketplaces_at(settings, clone))
    try:
        names.add(_coordinator_plugin_identity()[0])
    except Exception:  # noqa: BLE001 - verify_plugin_settings reports the manifest
        pass
    return sorted(
        key for key, on in enabled.items() if on and key.rsplit("@", 1)[-1] in names
    )


def verify_plugin_install_path(report: Report) -> None:
    """Read the installed-plugin record back OFF DISK and check that the path it
    names actually resolves to a plugin root.

    THIS IS THE STEP THE LESSON IS IN, and it is worth more than the write above.
    A plugin whose install path does not resolve disables the ENTIRE hook plane,
    and it does so silently: hooks fail open, so their absence produces no
    output at all, and nothing that runs inside a session can report it —
    a hook cannot report that hooks are broken. So the check runs here, pre-boot,
    and its failure lands on `<claude_home>/rules/`, which the harness reads with
    no interpreter and which survives a dead hook plane (see
    `write_session_verdict`).

    Never raises: a miss is a RECORDED verdict. Presence of the directory is not
    accepted on its own — the plugin manifest must be readable under it, because
    an empty directory at the right path resolves and serves nothing.

    An `enabledPlugins` key for the coordinator clone that no installed record
    carries is an unresolvable entry too: the harness enables a name nothing
    answers to, and the plugin's skills, agents and hooks never load.

    Each unresolvable entry carries a `reason` naming WHICH of the two probes
    failed and on WHAT path — `installPath` itself missing/not-a-directory, or
    `installPath` present but its `.claude-plugin/plugin.json` (`manifest_path`)
    missing or unreadable — rather than a bare "not resolvable" that a reader
    cannot act on when the registered path visibly exists on disk
    (claude-klabauter#26 (2)).

    ROOT CAUSE, confirmed against the real `example-retrieval-repo` checkout: `installPath`
    can name a directory MARKETPLACE, not a plugin root directly — it carries
    `.claude-plugin/marketplace.json` but no `.claude-plugin/plugin.json` of its
    own. `example-retrieval-repo`'s marketplace entry for the `example-retrieval-repo` plugin has
    `"source": "./plugin"`, and the real manifest sits at
    `<installPath>/plugin/.claude-plugin/plugin.json`. When the direct-root
    manifest probe misses AND `installPath` carries a marketplace manifest,
    `_resolve_marketplace_plugin_source` looks up the plugin (the part of `key`
    before `@`) in that marketplace's plugin list and re-probes the manifest
    under its relative `source`. A `source` that is not a plain relative string
    (a `github`/`url` object) is left alone — that shape names no local path
    this process can resolve, so it falls through to the ordinary
    manifest-missing reason.
    """
    record_path = _claude_home().joinpath(*_hook_plane_module().PLUGIN_RECORD_REL)
    result: dict = {
        "record_path": str(record_path),
        "expected_root": CLONES["coordinator-claude"]["dest"],
        "entries": [],
        "resolves": False,
    }
    enabled_keys = _enabled_coordinator_plugin_keys()
    try:
        data = json.loads(record_path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001 - an absent/unreadable record is a recorded miss
        result["read_error"] = f"{type(e).__name__}: {e}"
        report.plugin_install_path = result
        return

    plugins = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(plugins, dict):
        result["read_error"] = "record carries no 'plugins' object"
        report.plugin_install_path = result
        return

    for key, records in plugins.items():
        if not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            path = record.get("installPath")
            entry = {
                "key": key,
                "install_path": path,
                "path_exists": False,
                "manifest_readable": False,
                "pinned_sha": record.get("gitCommitSha"),
            }
            if isinstance(path, str) and path:
                root = Path(path)
                manifest_path = root.joinpath(*_hook_plane_module().PLUGIN_MANIFEST_REL)
                entry["manifest_path"] = str(manifest_path)
                entry["path_exists"] = root.is_dir()
                try:
                    manifest_path.read_bytes()
                    entry["manifest_readable"] = True
                except OSError:
                    pass

                if entry["path_exists"] and not entry["manifest_readable"]:
                    marketplace_path = root.joinpath(*_hook_plane_module().MARKETPLACE_MANIFEST_REL)
                    plugin_name = key.split("@", 1)[0]
                    source = (
                        _resolve_marketplace_plugin_source(marketplace_path, plugin_name)
                        if marketplace_path.is_file()
                        else None
                    )
                    if source:
                        sub_manifest = root.joinpath(source, *_hook_plane_module().PLUGIN_MANIFEST_REL)
                        entry["marketplace_source"] = source
                        entry["manifest_path"] = str(sub_manifest)
                        try:
                            sub_manifest.read_bytes()
                            entry["manifest_readable"] = True
                        except OSError:
                            pass
                        manifest_path = sub_manifest

                if not entry["path_exists"]:
                    entry["reason"] = f"installPath {path!r} is not a directory (or does not exist)"
                elif not entry["manifest_readable"]:
                    if entry.get("marketplace_source"):
                        entry["reason"] = (
                            f"installPath {path!r} is a directory marketplace; its plugin "
                            f"{plugin_name!r} names source {entry['marketplace_source']!r}, but "
                            f"no manifest is readable at {manifest_path}"
                        )
                    else:
                        entry["reason"] = (
                            f"installPath {path!r} exists, but its plugin manifest is missing or "
                            f"unreadable at {manifest_path}"
                        )
            else:
                entry["reason"] = "no installPath was recorded for this entry"
            result["entries"].append(entry)

    for key in enabled_keys:
        if not isinstance(plugins.get(key), list) or not plugins[key]:
            result["entries"].append(
                {
                    "key": key,
                    "install_path": None,
                    "path_exists": False,
                    "manifest_readable": False,
                    "pinned_sha": None,
                    "reason": "enabled in settings.json, but no installed plugin carries this key",
                }
            )

    result["unresolvable"] = [
        entry["key"]
        for entry in result["entries"]
        if not (entry["path_exists"] and entry["manifest_readable"])
    ]
    result["resolves"] = bool(result["entries"]) and not result["unresolvable"]
    report.plugin_install_path = result
    verdict = "OK" if result["resolves"] else "UNRESOLVABLE"
    _safe_print(
        f"[cloud_setup] plugin install paths: {verdict} "
        f"({len(result['entries'])} record(s), unresolvable: {result['unresolvable']})"
    )


def _find_doctrine_source() -> tuple[Path | None, list[str]]:
    """Search order for the global-doctrine source, first hit wins.

    A candidate is accepted only if it contains a readable `CLAUDE.md`. Returns
    the accepted candidate (or None) plus the full list of candidates tried, in
    order, so a miss can be reported with what was searched.

    Three candidates, each a source that actually ships doctrine: the cwd copy
    (a self-hosted runner checked out with one alongside it), any
    `/workspace/*/global-doctrine` (the claude.ai cloud-environment mount), and
    the coordinator-claude clone's `templates/global-doctrine` (published to
    `dbc-oduffy/agent-coordinator`, verified end-to-end 2026-09-07). Re-add a
    candidate when a new source starts shipping there, not in anticipation.
    """
    candidates: list[Path] = [Path.cwd() / "global-doctrine"]
    candidates.extend(sorted(Path("/workspace").glob("*/global-doctrine")))
    coordinator_dest = Path(CLONES["coordinator-claude"]["dest"])
    candidates.append(coordinator_dest / "templates" / "global-doctrine")

    tried = [str(c) for c in candidates]
    for cand in candidates:
        candidate_doctrine = cand / "CLAUDE.md"
        # is_file() does not
        # test readability (it only needs traversal permission on parent
        # dirs, not read permission on the leaf), so an unreadable CLAUDE.md
        # would previously win the search and a later, good candidate would
        # never be tried. os.access is skipped deliberately -- it lies under
        # some containers and on Windows -- in favour of actually attempting
        # the read and treating any failure as "this candidate is not it".
        try:
            candidate_doctrine.read_bytes()
        except OSError:
            continue
        return cand, tried
    return None, tried


def install_global_doctrine(report: Report) -> None:
    """Land the fleet's global doctrine into this VM's own `.claude` directory.

    Modelled on `coordinator/templates/cloud-env/setup.sh` phase 3b. Copies
    `CLAUDE.md` and every `rules/*.md` from the first accepted source
    candidate (see `_find_doctrine_source`) into `_claude_home()`.

    Copy, never mirror-and-prune: nothing already present under
    `<claude_home>` or its `rules/` is ever deleted or cleared — a
    self-hosted runner's `$HOME/.claude` may carry seeded content this must
    not eat. `CLAUDE.md` itself IS overwritten unconditionally, and that is
    correct, not a bug to "fix" into write-if-absent: per
    `coordinator/bin/check-global-doctrine-mirror.py`, the tracked
    `global-doctrine/` copy is the AUTHORITATIVE source and the `.claude`
    copy is the derived, live one.

    No source found is a RECORDED MISS, not an exception and not a silent
    skip: this function never raises for that case (a doctrine-blind VM is a
    real posture problem, but not one that should abort the whole cloud
    session), and the candidates tried are stashed onto `report` so
    `verify_global_doctrine` — and a human reading the report — can see
    exactly what was searched.
    """
    source, tried = _find_doctrine_source()
    if source is None:
        report.doctrine_candidates_tried = tried
        report.global_doctrine = {"source": None}
        _safe_print(
            "[cloud_setup] doctrine: FAIL (no copy found in any of "
            f"{tried} -- session runs doctrine-blind)"
        )
        return

    report.global_doctrine = {"source": str(source)}
    claude_home = _claude_home()
    claude_home.mkdir(parents=True, exist_ok=True)
    (claude_home / "CLAUDE.md").write_bytes((source / "CLAUDE.md").read_bytes())

    rules_src = source / "rules"
    if rules_src.is_dir():
        rules_dest = claude_home / "rules"
        rules_dest.mkdir(parents=True, exist_ok=True)
        rules_files = sorted(rules_src.glob("*.md"))
        # No per-file
        # isolation (deliberate: no rollback on a partial copy, see the
        # docstring above), but a mid-loop failure previously left the
        # step's detail as raw exception text with no way to tell "0 of N
        # landed" from "N-1 of N landed". copied_count is tracked here and
        # folded into the re-raised message so a partial rules set is
        # legible in the report without cross-referencing
        # verify_global_doctrine's disk read-back.
        copied_count = 0
        try:
            for md_file in rules_files:
                (rules_dest / md_file.name).write_bytes(md_file.read_bytes())
                copied_count += 1
        except Exception as e:
            raise RuntimeError(
                f"doctrine rules copy failed after {copied_count} of {len(rules_files)} "
                f"files (from {rules_src}): {type(e).__name__}: {e}"
            ) from e
    _safe_print(f"[cloud_setup] doctrine: OK -> {claude_home / 'CLAUDE.md'} (from {source})")


def verify_global_doctrine(report: Report) -> None:
    """Read back off disk whether global doctrine landed -- never asserts what
    `install_global_doctrine` just wrote in memory, only what is actually on
    disk now. Adds its disk-read facts onto the same `report.global_doctrine`
    dict `install_global_doctrine` started (which already holds `source`);
    it does not re-derive `source` itself.
    """
    claude_home = _claude_home()
    claude_md = claude_home / "CLAUDE.md"
    rules_dir = claude_home / "rules"
    exists = claude_md.is_file()
    size = claude_md.stat().st_size if exists else 0
    rules_count = len(list(rules_dir.glob("*.md"))) if rules_dir.is_dir() else 0
    if report.global_doctrine is None:
        report.global_doctrine = {"source": None}
    report.global_doctrine.update(
        {
            "claude_md_present": exists,
            "claude_md_size_bytes": size,
            "rules_file_count": rules_count,
        }
    )


# ---------------------------------------------------------------------------
# The example-retrieval-repo half.
#
# Contract (ratified — conform to it, do not re-derive): coordinator-content-repo
# coordinator/docs/wiki/cloud-preboot-install-contract.md § "The example-retrieval-repo half".
# Spec backlink: coordinator-content-repo
# docs/plans/2026-09-09-cloud-environment-install-mode-pre-boot.md § C8.
#
# ORDERING IS LOAD-BEARING, and it is the whole reason these functions sit at the
# END of `main`'s step list rather than beside the clones they resemble.
# example-retrieval-repo's installer seeds a concern into the machine-local registry, which
# the coordinator install trampoline and scripts/setup.py are what create. Run
# these earlier and the installer refuses — and the refusal reads as a
# example-retrieval-repo defect rather than an ordering one, which is how the hour is lost.
#
# Negative-spec for this half:
#   - NO dependency list is declared here. Example-retrieval-repo's installer derives the
#     pinned pre-boot set from its own tracked list at run time; a second copy
#     living here would be the copy nobody updates and the one that is stale.
#   - NO corpus is fetched by this script. The engine vector store is the lazy
#     tier whatever the transfer rate makes it look like it could afford — see
#     `Report.corpus`. The light tier is the UE addon installer's to fetch, in
#     the background (`start_ue_retrieval_install`).
#   - NO cloud DETECTION is performed here. The mode is the installer's own
#     decision from the documented harness signal (`resolve_cloud_mode`); this
#     caller passes `--cloud` because it KNOWS first-hand it is the cloud
#     provisioning entrypoint, which is an assertion, not an inference.
#   - The daemon port is never a literal in this file. It is read from the
#     example-retrieval-repo checkout's own `http_config.py`, the truth source the contract
#     names.
# ---------------------------------------------------------------------------


def locate_existing_checkout(name: str) -> Path | None:
    """First already-present checkout of *name*, or None.

    Two rungs, in order: the clone destination this module chose, then
    ``/workspace/<name>`` — the mount a claude.ai cloud environment uses for the
    repositories it checks out itself (the same mount `_find_doctrine_source`
    globs). An environment configured to check out example-retrieval-repo already has it on
    disk, and cloning a second copy would leave two trees where the registry key
    can only name one.

    A candidate must be a DIRECTORY containing a `.git` entry: a bare directory
    of the right name is not a checkout, and accepting one would register a
    registry key pointing at nothing.
    """
    if name in CLONES:
        candidates = [Path(CLONES[name]["dest"])]
    else:
        candidates = [root / name for root in retrieval_search_roots()]
    for cand in candidates:
        if cand.is_dir() and (cand / ".git").exists():
            return cand
    return None


def locate_authoring_tree() -> Path | None:
    """The mounted coordinator AUTHORING checkout, or None.

    Detected by the `.coordinator-dev-repo` sentinel at a checkout's root — the
    discriminant coordinator-content-repo's `CLAUDE.md` names as fleet-wide — never by a
    repository name and never by a hardcoded path. A pure consumer container has
    no such tree, which is a SUPPORTED shape and returns None rather than a
    failure.

    This script's own coordinator clone is excluded explicitly: it is the flat
    published mirror, the thing an authoring tree is being distinguished FROM,
    and it will never carry the sentinel.
    """
    own_clones = {Path(c["dest"]).as_posix() for c in CLONES.values()}
    for root in retrieval_search_roots():
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for cand in children:
            if cand.as_posix() in own_clones:
                continue
            if not cand.is_dir():
                continue
            if (cand / DEV_REPO_SENTINEL).exists() and (cand / ".git").exists():
                return cand
    return None


def _engine_guard_source() -> str:
    """The cloned engine's `trusted_root_guard.py` source text, or "" if unreadable.

    Both capability probes below read the SOURCE rather than importing and calling
    `is_trusted`: the answer is a property of the engine version this container
    happened to clone, and importing a sibling repo's module into this process to
    ask about its own trust boundary is a wider coupling than a substring read
    needs to be.
    """
    guard = Path(CLONES["klabauter"]["dest"]) / "coordinator_core" / "trusted_root_guard.py"
    try:
        return guard.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def engine_guard_honours_plugin_mirror_anchor() -> bool:
    """Whether THIS container's engine clone trusts a root by the served-mirror
    key, rather than only by `repos.content_root`.

    An older engine has only the content key as its coordinator anchor, so
    moving `repos.content_root` off the mirror there strips the mirror of its last
    anchor. The key split is therefore gated on this capability.

    Negative-spec — this is NOT the capability that decides whether the
    orchestrator accepts the served mirror, and gating on it does not make the
    pre-split arrangement work. That is
    `engine_guard_trusts_anchor_root_itself`: the mirror is a FLAT checkout whose
    plugin root IS the anchor path, and an engine matching strict descendants only
    refuses it however the keys are arranged. A reader who takes the gated
    fallback for a working shape re-derives exactly the abort this module
    documents.
    """
    return PLUGIN_MIRROR_LIVE_PATH_KEY in _engine_guard_source()


def engine_guard_trusts_anchor_root_itself() -> bool:
    """Whether THIS container's engine clone trusts a registry anchor's OWN root,
    not merely its strict descendants.

    This is the capability the install orchestrator's Phase-3 trusted-prefix gate
    actually turns on, and the reason it is probed separately from the mirror
    anchor. The served mirror is flat: its plugin root is the anchor path itself,
    spelled identically. An engine whose guard matches `<anchor>/...` only
    false-rejects the very clone the operator registered — no anchor is empty and
    the refusal names none, which is what makes the abort read as a
    misconfiguration rather than an engine version skew.

    Detected by the presence of the guard's `_at_or_under` helper, which is the
    named seam carrying the equality arm. Absence is not remediable from this
    script: every lever here is a path spelling or a registry value, and none of
    them can add an equality arm to a guard that has none. Widening trust to the
    mirror's PARENT, or setting `COORDINATOR_PLUGIN_ROOT_TRUSTED=1`, would both
    clear the gate while masking any genuinely-empty anchor on the next box —
    trading an abort that reports itself for a silence that does not. So this is
    recorded as a verdict and left to a publish, deliberately.
    """
    return "_at_or_under" in _engine_guard_source()


def locate_or_clone_repo(name: str, report: Report) -> None:
    """Resolve a rag-half checkout — locate first, clone only if absent.

    Records the resolved path onto ``report.rag_roots[name]`` so every later step
    reads ONE resolved value rather than re-deriving it (and possibly resolving
    differently once the clone exists).
    """
    found = locate_existing_checkout(name)
    if found is None:
        if name not in CLONES:
            # No URL supplied and nothing already mounted. This is a coordinator-
            # only environment, which is a supported shape, not a failure.
            report.rag_roots[name] = None
            print(
                f"[cloud_setup] {name}: skipped — no checkout on disk and "
                f"searched {', '.join(str(r) for r in retrieval_search_roots())}. "
                "Select it as a repository for this environment, or set "
                f"{RETRIEVAL_ROOT_ENV}. The retrieval half will not be installed."
            )
            return
        clone_repo(name)
        found = locate_existing_checkout(name)
    if found is None:
        report.rag_roots[name] = None
        raise RuntimeError(
            f"{name}: no checkout under any of {[str(r) for r in retrieval_search_roots()]} "
            "after the clone step — nothing later in this half can resolve it"
        )
    report.rag_roots[name] = str(found)
    print(f"[cloud_setup] {name}: {found}")


def retrieval_half_skipped(report: Report) -> bool:
    """True when the retrieval half was deliberately not installed.

    Distinguishes "no URL was supplied, so this environment is coordinator-only"
    from "a step failed". The dependent steps read this and skip with a recorded
    verdict rather than raising, because a raise here would fill the report with
    consequential failures for a shape the operator chose.
    """
    return (
        RETRIEVAL_REPO_SLUG in report.rag_roots
        and report.rag_roots.get(RETRIEVAL_REPO_SLUG) is None
    )


def _resolved_root(name: str, report: Report) -> Path:
    """The path `locate_or_clone_repo` recorded, or a raise naming the missing step."""
    resolved = report.rag_roots.get(name)
    if not resolved:
        raise RuntimeError(
            f"{name} was never resolved (its locate-or-clone step failed) — "
            "this step depends on it and reports rather than guessing a path"
        )
    return Path(resolved)


def _machine_local_argv() -> list[str]:
    """Argv for one `machine-local` invocation, resolved from the engine clone.

    Two rungs, after `coordinator_core.install._shared.resolve_machine_local_cli`
    (the PATH rung is deliberately absent — nothing has put this CLI on the
    setup script's PATH, and a `machine-local` found there would belong to some
    other install):

      1. ``<engine clone>/coordinator/templates/bin/_machine_local.py`` under this
         interpreter — the implementation, and the only rung that cannot be
         defeated by a missing executable bit or a Windows extension rule. The
         coordinator clone's copy is never run.
      2. ``<settings home>/bin/machine-local`` — the installed forwarder, which
         exists only once the trampoline has run.

    Re-implemented rather than imported for the same reason `_claude_home`
    re-implements its refusal: this module is dependency-free by design and
    `coordinator_core` is not importable from the ambient interpreter.
    """
    impl = Path(CLONES["klabauter"]["dest"]) / "coordinator" / "templates" / "bin" / "_machine_local.py"
    if impl.is_file():
        return [sys.executable, str(impl)]
    settings_home = os.environ.get("COORDINATOR_SETTINGS_HOME")
    if settings_home:
        forwarder = Path(settings_home) / "bin" / "machine-local"
        if forwarder.is_file():
            return [str(forwarder)]
    raise FileNotFoundError(
        f"no machine-local CLI: neither {impl} nor a forwarder under "
        f"COORDINATOR_SETTINGS_HOME={settings_home!r} — the coordinator install "
        "trampoline has not run, or this step is running before it"
    )


def sibling_repo_key(dirname: str) -> str:
    """Fleet convention: ``repos.<name, '-' as '_', lowercased>``."""
    return "repos." + dirname.replace("-", "_").lower()


def mounted_sibling_checkouts() -> "dict[str, Path]":
    """Every git checkout directly under a session source root, keyed by its
    fleet registry key. First root wins on a name collision."""
    found: dict[str, Path] = {}
    for root in session_source_roots():
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for child in children:
            if child.name.startswith(".") or not child.is_dir() or not (child / ".git").exists():
                continue
            found.setdefault(sibling_repo_key(child.name), child)
    return found


def register_mounted_sibling_keys(report: Report) -> None:
    """Register ``repos.<name>`` for each mounted sibling checkout, so memo
    routing and ``repos.<key>`` resolution reach every repo on the box.

    Never overwrites: a key already set (by an earlier step or the operator)
    keeps its value, and a path another key already names is not given a second
    identity (a publish mirror mounted as a sibling stays a mirror). Partial-
    tolerant and never raises: a sibling key is a convenience, and one refused
    write must not fail the retrieval-key step that follows.
    """
    try:
        argv = _machine_local_argv()
    except Exception as exc:  # noqa: BLE001 — recorded, never fatal
        report.machine_local_keys.setdefault("repos.*siblings", f"skipped: {exc}")
        return
    claimed = {str(v) for v in report.machine_local_keys.values()}

    def _ml(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [*argv, *args],
            capture_output=True,
            text=True,
            timeout=ML_SPAWN_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    for key, path in mounted_sibling_checkouts().items():
        # The served plugin mirror is a publish target, never a memo receiver.
        if path.name == "agent-coordinator":
            continue
        if key in report.machine_local_keys or key in MACHINE_LOCAL_REPO_KEYS.values() or str(path) in claimed:
            continue
        existing = _ml("get", key)
        if existing.returncode == 0 and existing.stdout.strip():
            report.machine_local_keys[key] = existing.stdout.strip()
            continue
        result = _ml("set", key, str(path))
        report.machine_local_keys[key] = (
            str(path) if result.returncode == 0
            else f"failed (exit {result.returncode}): {result.stderr.strip()}"
        )


#: Machine-local keys the fleet's test gates and run-scratch claims refuse to
#: start without, and the directory each gets beside the managed Temp root. A
#: workstation's operator sets them once with `machine-local set`; a cloud
#: container has no operator, so provisioning does.
SCRATCH_ROOT_KEYS: dict[str, str] = {
    "paths.scratch_root": "coordinator-scratch",
    "paths.build_root": "coordinator-build",
}

#: The UE addon's own build-scratch key, placed under ``paths.build_root`` when
#: its checkout is on the box.
UE_ADDON_BUILD_SCRATCH_KEY = f"{RETRIEVAL_MODULE_PREFIX}_ue_addon.build_scratch_root"

_TEMP_LAYOUT_MODULE_REL = Path("coordinator_core") / "temp_layout.py"
_LOCKED_WRITE_MODULE_REL = Path("coordinator_core") / "locked_write.py"
_engine_modules: dict = {}


def _engine_module(rel: Path):
    """The engine module at `rel`, loaded once by file path for the same
    reason and from the same two trees as `_hook_plane_module`."""
    if rel in _engine_modules:
        return _engine_modules[rel]
    import importlib.util

    name = f"_cloud_setup_{rel.stem}"
    for path in (
        Path(__file__).resolve().parent.parent / rel,
        Path(CLONES["klabauter"]["dest"]) / rel,
    ):
        if not path.is_file():
            continue
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        # trap: the modules declare dataclasses, which resolve their own module through sys.modules.
        sys.modules[name] = module
        spec.loader.exec_module(module)
        _engine_modules[rel] = module
        return module
    raise RuntimeError(f"{rel} not found beside this script or in the engine clone")


def try_file_lock(path: Path) -> "int | None":
    """Take the OS lock on `path` without waiting: an open descriptor, or None when another
    holder has it. invariant: the kernel releases it when the holder dies, so nothing here
    reads a pid to decide liveness, and the file is never unlinked (two openers would then
    lock two files)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if _engine_module(_LOCKED_WRITE_MODULE_REL)._plat_try_lock(fd):
            return fd
    except BaseException:
        os.close(fd)
        raise
    os.close(fd)
    return None


def release_file_lock(fd: int) -> None:
    try:
        _engine_module(_LOCKED_WRITE_MODULE_REL)._plat_unlock(fd)
    finally:
        os.close(fd)


#: Held by whichever process is installing into the shared retrieval interpreter: the
#: work-target worker's write profile, the UE worker's structural step, the uv cache clean.
RETRIEVAL_ENV_LOCK = RAG_INSTALL_DEFERRED_LOG.with_name("retrieval-interpreter-install.lock")
ENV_LOCK_POLL_S = 2.0


@contextlib.contextmanager
def interpreter_install_lock(wait_s: float = 0.0, *, sleep=time.sleep, clock=time.monotonic):
    """Hold `RETRIEVAL_ENV_LOCK`; yields False when it stayed taken for `wait_s`."""
    deadline = clock() + wait_s
    fd = try_file_lock(RETRIEVAL_ENV_LOCK)
    while fd is None and clock() < deadline:
        sleep(ENV_LOCK_POLL_S)
        fd = try_file_lock(RETRIEVAL_ENV_LOCK)
    try:
        yield fd is not None
    finally:
        if fd is not None:
            release_file_lock(fd)


def scratch_root_targets(report: Report) -> "dict[str, Path]":
    """Registry key -> directory for every scratch key this container carries.

    Each sits under the parent the engine's own Temp layout resolves
    (`temp_layout._disk_backed_parent` of the process temp dir), so nothing here
    spells a host path and the roots stay off a RAM-backed temp dir. The
    container lives for one session, so its temp dir is already session-scoped.
    """
    parent = _engine_module(_TEMP_LAYOUT_MODULE_REL)._disk_backed_parent(Path(tempfile.gettempdir()))
    targets = {key: parent / dirname for key, dirname in SCRATCH_ROOT_KEYS.items()}
    addon_key = MACHINE_LOCAL_REPO_KEYS[RETRIEVAL_UE_ADDON_SLUG]
    if report.rag_roots.get(RETRIEVAL_UE_ADDON_SLUG) or addon_key in mounted_sibling_checkouts():
        targets[UE_ADDON_BUILD_SCRATCH_KEY] = targets["paths.build_root"] / RETRIEVAL_UE_ADDON_SLUG
    return targets


def register_scratch_roots(report: Report) -> None:
    """Set the scratch and build roots in the machine-local registry and create
    their directories.

    Never overwrites: a key that already answers keeps its value, and its
    directory is created too when it is gone. Each key's verdict lands in
    ``report.machine_local_keys``; a write or a directory that was refused
    raises once every key has been tried.
    """
    targets = scratch_root_targets(report)
    for key in targets:
        report.machine_local_keys.setdefault(key, "skipped: no machine-local CLI resolved")
    argv = _machine_local_argv()

    def _ml(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [*argv, *args],
            capture_output=True,
            text=True,
            timeout=ML_SPAWN_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    refused: list[str] = []
    for key, directory in targets.items():
        existing = _ml("get", key)
        current = existing.stdout.strip() if existing.returncode == 0 else ""
        directory = Path(current) if current else directory
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            report.machine_local_keys[key] = f"failed to create {directory}: {exc}"
            refused.append(key)
            continue
        if current:
            report.machine_local_keys[key] = current
            continue
        result = _ml("set", key, str(directory))
        if result.returncode == 0:
            report.machine_local_keys[key] = str(directory)
        else:
            report.machine_local_keys[key] = (
                f"failed (exit {result.returncode}): {result.stderr.strip()}"
            )
            refused.append(key)
    if refused:
        raise RuntimeError(f"not usable: {', '.join(f'{key} ({report.machine_local_keys[key]})' for key in refused)}")


def register_machine_local_repo_keys(report: Report) -> None:
    """Write ``repos.project_rag`` and ``repos.project_rag_ue_addon`` into the
    machine-local registry, so a session resolves either checkout by key rather
    than by a literal path this script happened to choose.

    Both keys in one step: they are one fact about this box (where the rag half
    lives), and splitting them would let the report show half a registry as a
    clean pass. Each key's verdict is recorded individually inside
    ``report.machine_local_keys``, so a partial write is still legible — and a
    partial write is a PASS: the step fails only when nothing landed at all, so
    one unmounted checkout does not bury the keys that were written.

    A key with no resolved checkout is recorded as skipped, not raised: the
    locate-or-clone step already failed loudly for that checkout, and failing
    here too blocked nothing yet read as the registry write itself breaking. Only
    a write that was attempted and refused fails the step.

    The registry lives under COORDINATOR_SETTINGS_HOME, which `set_engine_env`
    put in this process' environment — the child inherits it.
    """
    register_mounted_sibling_keys(report)
    if retrieval_half_skipped(report):
        print("[cloud_setup] registry keys: skipped — retrieval half not installed.")
        return

    # Seed both verdicts BEFORE the resolver can raise. _machine_local_argv
    # raises when neither rung is available, and the keys were left as {} —
    # indistinguishable in the report from a step that never ran, against a
    # docstring promising each key's verdict individually.
    for _key in MACHINE_LOCAL_REPO_KEYS.values():
        report.machine_local_keys.setdefault(_key, "skipped: no machine-local CLI resolved")
    argv = _machine_local_argv()
    failures: list[str] = []
    landed: list[str] = []
    for name, key in MACHINE_LOCAL_REPO_KEYS.items():
        root = report.rag_roots.get(name)
        if not root:
            report.machine_local_keys[key] = "skipped: no resolved checkout"
            continue
        result = subprocess.run(
            [*argv, "set", key, root],
            capture_output=True,
            text=True,
            timeout=ML_SPAWN_TIMEOUT_S,
            # stdin explicitly closed, not inherited; see _git_clone's comment.
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode == 0:
            report.machine_local_keys[key] = root
            landed.append(key)
        else:
            report.machine_local_keys[key] = f"failed (exit {result.returncode}): {result.stderr.strip()}"
            failures.append(f"{key} (exit {result.returncode})")
    # Partial-tolerant: one unresolvable key must not discard the ones that DID
    # land, nor report a registry that is mostly correct as a failed step. An
    # unresolvable retrieval checkout is the ordinary shape of a container that
    # simply did not mount it, and failing the whole step over it buried the
    # keys that were written under a red row nobody could act on.
    if failures and not landed:
        raise RuntimeError("machine-local registry writes failed: " + ", ".join(failures))
    if failures:
        print(
            "[cloud_setup] registry keys: "
            f"{len(landed)} landed, unresolved: {', '.join(failures)}"
        )
def install_hooks_fleet(report: Report) -> None:
    """Install the Session-Id-stamping git hooks into every repo this script
    just registered, and ASSERT the install landed — never trust the
    installer's own rc.

    Vehicle: `<klabauter clone>/coordinator/bin/coordinator-ensure-hooks-fleet.py`.
    That path is a LITERAL join, not routed through a content-root resolver —
    the published mirror carries both `coordinator/bin` and a flat `bin/` as
    two distinct percolate namespaces and has no `.claude-plugin/plugin.json`,
    so a content-root probe would resolve wrong there; `engine_root.py` owns
    that plane and this join deliberately bypasses it.

    Placement matters: this runs AFTER `register_machine_local_repo_keys`
    (called from `main`, not enforced here) because the fleet installer
    enumerates `repos.*` registry keys — running it before registration
    heals nothing, the exact silent-no-op shape this function exists to
    catch.

    `coordinator-ensure-hooks-fleet` "always exits 0" by contract (its own
    docstring) and its underlying `ensure_hooks_fleet` returns 0 on every
    path including "no registered repos found" — so rc alone cannot
    distinguish an install from a no-op. That is precisely the failure mode
    `state/bug-backlog/2026-08-25-hook-emitters-exit-0-having-installed-no-*.yaml`
    records for the single-repo emitters this fleet script wraps, reproduced
    against a shallow clone under a sandboxed HOME — exactly this container's
    shape. So this step STATs `.git/hooks/prepare-commit-msg` in each repo
    this process itself registered (`TRUST_ANCHOR_KEYS`' destinations) after
    the call, and raises naming which repo/hook is missing, rather than
    reporting the subprocess's own exit code as the verdict.

    SECOND vehicle, not only the fleet one, and BOTH before the STAT: the
    fleet walk's own worktree/mirror classification (`_is_coordinator_
    worktree`) deliberately excludes a repo with no `CLAUDE.md`/cross-repo
    marker as a push-mirror it must not touch — correct on a workstation,
    where klabauter is purely a publish destination separate from a real
    `agent_klabauter` checkout. In THIS container `repos.agent_klabauter` is
    pointed at this very klabauter clone (there is no other engine root to
    name), which carries neither marker, so the fleet silently never
    attempts a hook there — 100% of cloud boots, not a flake; the downstream
    report is `hooks.preuse_bash_dispatch` finding no `_origin_worktree` for
    a commit made in it. This function therefore also calls
    `coordinator-ensure-prepare-commit-msg-hook.py` directly, per
    `TRUST_ANCHOR_KEYS` destination, with that repo as `cwd` — bypassing the
    fleet's classification question for the two repos THIS script already
    knows must carry the hook, rather than teaching the shared classifier a
    cloud-specific carve-out it cannot detect on its own. The STAT-based
    assertion below is unchanged and remains the actual verdict: this is a
    second, best-effort install PATH, not a second trust boundary.

    Dependency-free by design (module docstring): both vehicle scripts are
    invoked as subprocesses; `git_hook_install` machinery is never imported
    here.
    """
    engine_root = Path(CLONES["klabauter"]["dest"])
    vehicle = engine_root / "coordinator" / "bin" / "coordinator-ensure-hooks-fleet.py"
    if not vehicle.is_file():
        raise FileNotFoundError(
            f"hooks-fleet vehicle not found at {vehicle} — the klabauter clone "
            "is absent or its layout changed"
        )

    result = subprocess.run(
        ["python3", str(vehicle)],
        capture_output=True,
        text=True,
        timeout=MACHINE_LOCAL_TIMEOUT_S,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)

    # ROOT CAUSE this closes: the fleet walk's own `_is_coordinator_worktree`
    # classifier (coordinator/bin/lib/git_hook_install.py) tells a genuine
    # push-mirror (no CLAUDE.md / cross-repo marker) apart from a working
    # tree it should install into — correct on a WORKSTATION, where
    # `repos.agent_klabauter` names an authoring checkout and the klabauter
    # clone is purely a publish destination. In THIS container there is no
    # separate agent-klabauter checkout: `seed_trust_anchor_keys` points
    # `repos.agent_klabauter` at this very klabauter clone (the only engine
    # root that exists here), which carries neither marker and so the fleet
    # classifies it `mirror` and silently never attempts a hook there —
    # deterministically, every cloud boot, not a flake. Downstream:
    # `hooks.preuse_bash_dispatch` sees no `_origin_worktree` routing key for
    # commits made in this checkout and the guard chain cannot evaluate.
    # Fixed here, not in the classifier: the classifier's heuristic is
    # correct for the fleet-wide case (14 other repos on a real workstation),
    # and this script is the one place that already knows — by construction,
    # via `TRUST_ANCHOR_KEYS` — exactly which two destinations MUST carry the
    # hook regardless of that heuristic. Calling the single-repo vehicle
    # directly, per destination, bypasses the classification question
    # entirely rather than teaching the classifier a cloud-specific carve-out
    # it has no way to detect on its own.
    single_repo_vehicle = (
        engine_root / "coordinator" / "bin" / "coordinator-ensure-prepare-commit-msg-hook.py"
    )
    if single_repo_vehicle.is_file():
        for clone_name in TRUST_ANCHOR_KEYS:
            repo_root = Path(CLONES[clone_name]["dest"])
            if not repo_root.is_dir():
                continue
            try:
                single_result = subprocess.run(
                    ["python3", str(single_repo_vehicle)],
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    timeout=MACHINE_LOCAL_TIMEOUT_S,
                    stdin=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception as exc:  # noqa: BLE001 - the STAT check below is
                # the real verdict; this direct top-up is a best-effort
                # second install path, never the sole gate.
                print(
                    f"[cloud_setup] direct hook install into {clone_name} "
                    f"({repo_root}) failed to run: {exc}",
                    file=sys.stderr,
                )
                continue
            if single_result.stdout:
                print(single_result.stdout, end="")
            if single_result.stderr:
                print(single_result.stderr, end="", file=sys.stderr)
    else:
        print(
            f"[cloud_setup] single-repo hook vehicle not found at "
            f"{single_repo_vehicle} — relying on the fleet walk alone",
            file=sys.stderr,
        )

    checked: dict[str, bool] = {}
    missing: list[str] = []
    for clone_name in TRUST_ANCHOR_KEYS:
        repo_root = Path(CLONES[clone_name]["dest"])
        hook_path = repo_root / ".git" / "hooks" / "prepare-commit-msg"
        # Presence alone (`is_file()`) is
        # satisfied by a stale, zero-byte, or hand-authored non-executable
        # hook surviving an earlier aborted run; require it be executable too,
        # since git silently skips a non-executable hook at commit time.
        landed = hook_path.is_file()
        if os.name != "nt":
            landed = landed and os.access(hook_path, os.X_OK)
        checked[str(hook_path)] = landed
        if not landed:
            missing.append(f"{clone_name}: {hook_path}")

    report.hooks_fleet = {
        "vehicle": str(vehicle),
        "exit_code": result.returncode,
        "hooks_checked": checked,
    }
    if missing:
        raise RuntimeError(
            "prepare-commit-msg hook missing after coordinator-ensure-hooks-fleet "
            f"(exit {result.returncode}): " + ", ".join(missing)
        )


#: Publish mirrors this script seeds, as `{repo slug: machine-local key}`.
#: A publish mirror is a SEPARATE clone from the engine root: `repos.
#: agent_klabauter` names the deployed engine (`/root/klabauter`, checked out
#: on `main` with a live push remote), and pointing a publish target at it makes
#: a round commit and push straight onto the published mirror's default branch.
#: The two keys are deliberately different keys for that reason, and this step
#: refuses to write the engine root into the publish one.
PUBLISH_MIRROR_KEYS: dict[str, str] = {
    "agent-klabauter": "publish.mirrors.agent_klabauter.path",
}


def register_publish_mirror_keys(report: Report) -> None:
    """Point `publish.mirrors.*` at a mirror checkout when this container has a
    SEPARATE one, and record why when it does not.

    Cloud is the environment where the percolate/publish path breaks first,
    because nothing here seeds these keys: a container gets `repos.
    agent_klabauter` (the engine clone this script makes) and nothing else, so
    the first publish dies on an unset key with no checkout in sight. Where the
    environment ALSO mounted the publish repo — the ordinary shape when an
    operator selects it for the session — that checkout is the right value and
    is registered here, pre-boot, instead of being set by hand in the session
    that hits the failure.

    NEVER the engine clone. `locate_existing_checkout` returns this script's own
    `CLONES` destination first for a name it clones, which for `agent-klabauter`
    IS `/root/klabauter`; writing that into a publish key is the live trap this
    key split exists to prevent, so a candidate equal to the engine clone is
    rejected with a recorded reason rather than registered.

    Additive and non-fatal: a key that cannot be resolved or written is recorded
    on the report and the step returns. Nothing else in the boot depends on it,
    and failing the run over an absent publish mirror would break every container
    that has no reason to publish.
    """
    argv = _machine_local_argv()
    for slug, key in PUBLISH_MIRROR_KEYS.items():
        engine_clone = Path(CLONES[slug]["dest"]).resolve() if slug in CLONES else None
        candidate = None
        for root in retrieval_search_roots():
            cand = root / slug
            if cand.is_dir() and (cand / ".git").exists() and cand.resolve() != engine_clone:
                candidate = cand
                break
        if candidate is None:
            report.machine_local_keys[key] = (
                "skipped: no publish checkout of {0} separate from the engine clone "
                "at {1}".format(slug, engine_clone)
            )
            continue
        result = subprocess.run(
            [*argv, "set", key, str(candidate)],
            capture_output=True,
            text=True,
            timeout=ML_SPAWN_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        report.machine_local_keys[key] = (
            str(candidate)
            if result.returncode == 0
            else "failed (exit {0}): {1}".format(result.returncode, result.stderr.strip())
        )


def _resolve_rag_project_root(report: Report) -> str:
    """Which project the pre-boot daemon is installed against.

    The single `/workspace/*` checkout when there is exactly one, else the
    example-retrieval-repo clone itself. The
    workspace rung is the session's own repository — the thing an operator will
    ask questions about. The fallback is not arbitrary: example-retrieval-repo-on-example-retrieval-repo
    is that repo's own canonical Python case, so a box with no workspace mount
    still gets a project root its owner recognises rather than a blank one.

    Recorded onto the report either way, because "which project" is not
    inferable afterwards from the MCP entry — the HTTP registration carries a URL
    and nothing else.
    """
    checkouts = []
    for root in retrieval_search_roots():
        if not root.is_dir():
            continue
        checkouts = [
            cand for cand in sorted(root.iterdir())
            if cand.is_dir() and (cand / ".git").exists()
        ]
        if checkouts:
            break
    if len(checkouts) == 1:
        return str(checkouts[0])
    if len(checkouts) > 1:
        # More than one mount and no way to tell which the operator meant. The
        # earlier version took whichever sorted first, which is a coin toss made
        # silently and then baked into a registration nothing can read back.
        # This fleet routinely mounts six or more. Record the ambiguity and fall
        # back to the one root that is defensible without guessing.
        report.rag_project_root_ambiguity = [c.name for c in checkouts]
        return str(_resolved_root(RETRIEVAL_REPO_SLUG, report))
    return str(_resolved_root(RETRIEVAL_REPO_SLUG, report))


def _defer_rag_install(argv: list[str], report: Report) -> None:
    """Restart the retrieval installer detached, its output to a log file.

    The foreground attempt hit `RAG_INSTALL_BUDGET_S` and was killed by
    `subprocess.run`; the installer is resumable (pip/uv caches are warm), so
    the rerun continues rather than repeats. Recorded as `deferred` with the
    log path, and never raised: the pipeline's remaining steps are the ones the
    budget exists to protect.
    """
    RAG_INSTALL_DEFERRED_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(RAG_INSTALL_DEFERRED_LOG, "ab") as log:
        proc = subprocess.Popen(
            argv,
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    report.rag_install["deferred"] = {
        "reason": f"foreground install exceeded {RAG_INSTALL_BUDGET_S}s",
        "pid": proc.pid,
        "log": str(RAG_INSTALL_DEFERRED_LOG),
    }
    _safe_print(
        f"[cloud_setup] cloud install: exceeded {RAG_INSTALL_BUDGET_S}s; continuing in the "
        f"background (pid {proc.pid}), log {RAG_INSTALL_DEFERRED_LOG}."
    )


#: History the mounted checkouts are deepened to. The platform mounts them shallow, so an
#: executor verifying an older SHA (`priorShippedIn`, a git-history test) finds no object and
#: reports the checkout as broken. Bounded by date, not unshallowed: a full fetch of a
#: 26k-commit repo is the unbounded transfer this bound exists to refuse.
HISTORY_DEEPEN_DAYS = 180
#: Mounted checkouts fetched to FULL history instead: other repos' tests pin SHAs in these
#: (agent-klabauter's schema-drift tests pin coordinator-content-repo SHAs older than any date bound would keep).
#: Matched by the root marker file, never by name: a publish rewrites the name.
FULL_HISTORY_MARKER = ".coordinator-dev-repo"
HISTORY_DEEPEN_LOG = Path("/root/history-deepen.log")


def deepen_shallow_checkouts(report: Report) -> None:
    """Start one detached `git fetch --shallow-since` per mounted SHALLOW checkout.

    Shallowness is read off `.git/shallow` (no spawn). The fetch is a remote round trip, so it
    runs in the background and never holds boot; a failure lands in the log only. Checkouts
    this script clones itself (`CLONES`) are left alone — they are engine/plugin mirrors, not
    work targets.
    """
    own = {Path(c["dest"]).resolve() for c in CLONES.values()}
    since = time.strftime("%Y-%m-%d", time.gmtime(time.time() - HISTORY_DEEPEN_DAYS * 86400))
    started: dict = {}
    for root in session_source_roots():
        try:
            children = sorted(root.iterdir()) if root.is_dir() else []
        except OSError:
            continue
        for cand in children:
            if not (cand / ".git" / "shallow").is_file() or cand.resolve() in own:
                continue
            depth = "--unshallow" if (cand / FULL_HISTORY_MARKER).exists() else f"--shallow-since={since}"
            HISTORY_DEEPEN_LOG.parent.mkdir(parents=True, exist_ok=True)
            with open(HISTORY_DEEPEN_LOG, "ab") as log:
                proc = subprocess.Popen(
                    ["git", "-C", str(cand), "fetch", "--quiet", depth, "origin"],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            started[str(cand)] = {"pid": proc.pid, "depth": depth}
    report.history_deepen = {"started": started, "log": str(HISTORY_DEEPEN_LOG)}


#: The fixed port every `type: "http"` hook in the coordinator plugin's hooks.json dials.
HOOK_FORWARDER_PORT = 47623
HOOK_FORWARDER_LOG = Path("/root/http-hook-forwarder.log")
#: Stdlib-only standalone twin shipped by this engine; used when the plugin tree carries none.
ENGINE_FORWARDER = Path(__file__).resolve().parent.parent / "coordinator_core" / "warm" / "http_hook_forwarder.py"


def start_hook_forwarder(report: Report) -> None:
    """Start the coordinator plugin's http hook forwarder, detached, unless the port is held.

    Every coordinator hook is `type: "http"` against the forwarder, including the SessionStart
    op that would start it, so nothing in a cloud container starts it but this step. With the
    port closed each hook fails open and every Bash guard silently allows.
    """
    try:
        socket.create_connection(("127.0.0.1", HOOK_FORWARDER_PORT), timeout=0.25).close()
        report.hook_forwarder = {"already_bound": True}
        return
    except OSError:
        pass
    forwarder = Path(CLONES["coordinator-claude"]["dest"]) / "hooks" / "http_hook_forwarder.py"
    if not forwarder.is_file():
        forwarder = ENGINE_FORWARDER
    if not forwarder.is_file():
        raise FileNotFoundError(f"{forwarder} absent; every http hook will fail open")
    HOOK_FORWARDER_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(HOOK_FORWARDER_LOG, "ab") as log:
        proc = subprocess.Popen(
            [sys.executable, str(forwarder)],
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    report.hook_forwarder = {"pid": proc.pid, "path": str(forwarder), "log": str(HOOK_FORWARDER_LOG)}


def reprobe_hook_transport(report: Report) -> None:
    """Refresh `report.hook_transport` at the end of setup, just before the hook-plane
    verdict: the forwarder is a detached child that may bind after the earlier probe.
    Retries briefly while the port is dark."""
    import time

    for attempt in range(_REPROBE_ATTEMPTS):
        report.hook_transport = _probe_hook_transport()
        if report.hook_transport.get("listening") is not False:
            return
        if attempt < _REPROBE_ATTEMPTS - 1:
            time.sleep(_REPROBE_PAUSE_S)


_REPROBE_ATTEMPTS = 4
_REPROBE_PAUSE_S = 0.5


RAG_INSTALL_OUTPUT_LOG = Path("/root/example-retrieval-repo-cloud-install-output.log")  # abs-path-ok: single-host cloud VM entrypoint (module docstring)
SETUP_OUTPUT_LOG = Path("/root/cloud-setup-setup-py-output.log")  # abs-path-ok: single-host cloud VM entrypoint (module docstring)
_OUTPUT_TAIL_CHARS = 1500


def _output_tail(text: str) -> str:
    return (text or "").strip()[-_OUTPUT_TAIL_CHARS:]


def _keep_failed_output(log: Path, text: str, verdict: dict) -> None:
    """Persist a failing child's combined output where the session can read it
    after boot, and name the file on `verdict`. A failed write is recorded, never raised."""
    try:
        log.write_text(text or "", encoding="utf-8", newline="\n")
        verdict["output_log"] = str(log)
    except OSError as exc:
        verdict["output_log"] = f"unwritable: {exc}"


def _egress_refusal(host: str) -> "str | None":
    """None when `host` answers over HTTPS through this process's proxy settings, else why
    not. Any HTTP status from the host is an answer; a refused tunnel, a proxy-auth
    demand, a name that does not resolve and a timeout are not."""
    import urllib.error
    import urllib.request

    try:
        urllib.request.urlopen(
            urllib.request.Request(f"https://{host}/", method="HEAD"), timeout=EGRESS_PROBE_TIMEOUT_S
        ).close()
    except urllib.error.HTTPError as exc:
        return f"the proxy answered {exc.code}" if exc.code == 407 else None
    except (OSError, ValueError) as exc:
        return " ".join(str(getattr(exc, "reason", None) or exc).split())[:200] or type(exc).__name__
    return None


def _github_auth() -> "str | None":
    """How this process authenticates to GitHub: the token variable that is set, `gh` when
    its own status check passes, else None."""
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        if os.environ.get(name):
            return name
    gh = shutil.which("gh")
    if not gh:
        return None
    try:
        status = subprocess.run(
            [gh, "auth", "status"],
            capture_output=True,
            timeout=GH_AUTH_PROBE_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return "gh" if status.returncode == 0 else None


def check_retrieval_prerequisites(report: Report) -> None:
    """Check, before the retrieval installer runs, what it needs from outside the box:
    GitHub auth and every host in `RETRIEVAL_EGRESS_HOSTS`.

    Each gap is recorded with what the session is not served for it, and the step
    raises naming them all, so the report and the session surfaces say which host
    is closed instead of a download failing inside the installer. The installer
    still runs and serves what it can reach.
    """
    if retrieval_half_skipped(report):
        report.retrieval_prerequisites = {"skipped": "retrieval half not installed"}
        return
    from concurrent.futures import ThreadPoolExecutor

    hosts = list(RETRIEVAL_EGRESS_HOSTS)
    with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
        refusals = dict(zip(hosts, pool.map(_egress_refusal, hosts)))
    auth = _github_auth()
    gaps = [
        {"what": host, "reason": reason, "not_served": RETRIEVAL_EGRESS_HOSTS[host]}
        for host, reason in refusals.items()
        if reason
    ]
    if auth is None:
        gaps.append({
            "what": "GitHub auth",
            "reason": "neither GH_TOKEN nor GITHUB_TOKEN is set and `gh auth status` does not pass",
            "not_served": RETRIEVAL_GITHUB_AUTH_LOSS,
        })
    report.retrieval_prerequisites = {
        "github_auth": auth,
        "reachable": [host for host in hosts if not refusals[host]],
        "gaps": gaps,
    }
    if gaps:
        raise RuntimeError(
            "missing before the retrieval install: "
            + "; ".join(f"{gap['what']} ({gap['reason']}), not served: {gap['not_served']}" for gap in gaps)
        )


def run_example_retrieval_repo_cloud_install(report: Report) -> None:
    """Run example-retrieval-repo's installer in ITS cloud pre-boot mode.

    Argv: ``--cloud`` (the mode's explicit operator flag), ``--non-interactive``
    (no prompt can be answered here), ``--project-root <resolved>``. Nothing else
    — every skip cloud mode performs is that mode's own decision, and
    re-asserting one here would create a second place to keep in step.

    ``--cloud`` installs example-retrieval-repo's READ profile: enough to query pre-built
    indexes and embeddings pulled down to the box, including the serving query
    encoders it prefetches on every profile. The write profile (torch,
    index-side weights, scip builds) and the test extra are left out; a write
    or test entry point run without them names the missing packages and the
    install command. The per-OS persistent service is also that mode's own
    skip; this module asserts nothing about either. The installer does not stop
    on a daemon that is not ready yet: it goes on, reads the daemon again at
    its end, and a box with no serving URL declares its own standalone role.
    This module provisions no encoder artefact and repeats no installer step.

    Addons install INSIDE this call, never as a step of this module: the
    ``--cloud`` install runs each addon's own declared cloud pre-boot step,
    discovered off the machine-local ``repos.*`` roots (example-retrieval-repo 447ab39d4).
    So this module names no addon step; its obligation is only that
    `register_machine_local_repo_keys` has written each located addon's key
    first, and that RAG_INSTALL_TIMEOUT_S covers the addon steps too.

    ``--cloud`` is an ASSERTION, not a detection. This module IS the cloud
    provisioning entrypoint (see the module docstring), so it knows the mode
    first-hand; `resolve_cloud_mode` accepts the explicit flag for exactly this
    caller, and consults `env_locality` only to corroborate. No branch here is
    taken on locality.

    The child's stdout is printed in full, on success as well as failure. It
    carries two things nothing else records: the LSP PATH requirement this
    installer deliberately does not persist (the session's environment is
    already fixed, so an rc write cannot reach it — that leg belongs in the
    environment-variable box), and the paragraph stating what a correctly
    installed lean box reports about itself. Both must land in the setup log, or
    the first operator to read /health treats a working install as broken.
    """
    if retrieval_half_skipped(report):
        print("[cloud_setup] cloud install: skipped — retrieval half not installed.")
        return

    rag_root = _resolved_root(RETRIEVAL_REPO_SLUG, report)
    installer = (
        rag_root
        / f"{RETRIEVAL_MODULE_PREFIX}_scripts"
        / f"install_{RETRIEVAL_MODULE_PREFIX}_plugin.py"
    )
    if not installer.is_file():
        raise FileNotFoundError(
            f"{RETRIEVAL_REPO_SLUG} installer not found at {installer} — the checkout is "
            "incomplete or its layout changed"
        )
    project_root = _resolve_rag_project_root(report)
    # sys.executable, not a bare "python3": under an interpreter that is not the
    # first python3 on PATH the installer would resolve a different one than
    # everything around it, and the pre-boot set would land where the rest of
    # the run does not look. _machine_local_argv already does this.
    argv = [
        sys.executable,
        str(installer),
        "--cloud",
        "--non-interactive",
        "--project-root",
        project_root,
    ]
    report.rag_install = {
        "installer": str(installer),
        "project_root": project_root,
        "argv": argv,
        "exit_code": None,
    }
    # stderr is FOLDED INTO stdout rather than captured beside it. The installer
    # routes its most consequential lines to stderr -- the boot-postcondition
    # ERROR and its log dump, the harness/locality disagreement WARNING, the
    # interpreter probe line -- and exits 0 on some of them. Capturing stderr
    # only to interpolate into the raise below discarded those lines on exactly
    # the runs where they mattered, leaving the setup log reading "OK" for a box
    # whose daemon does not boot. Review: coordinator:code-reviewer (P1).
    try:
        result = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=min(RAG_INSTALL_BUDGET_S, RAG_INSTALL_TIMEOUT_S),
            # stdin explicitly closed, not inherited; see _git_clone's comment. The
            # installer's own --non-interactive is not relied on alone: a prompt
            # gated on isatty rather than on the flag would otherwise block for the
            # whole budget.
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        _defer_rag_install(argv, report)
        return
    _safe_print(result.stdout.rstrip())
    report.rag_install["exit_code"] = result.returncode
    if result.returncode != 0:
        _keep_failed_output(RAG_INSTALL_OUTPUT_LOG, result.stdout, report.rag_install)
        raise RuntimeError(
            f"{RETRIEVAL_REPO_SLUG} installer exited {result.returncode}; combined output in "
            f"{RAG_INSTALL_OUTPUT_LOG}, tail: {_output_tail(result.stdout)}"
        )

    _fold_install_timing_into_report(rag_root, report)

    # coordinator-content-repo#85 row 5. `--cloud` mode installs a pinned, narrow pre-boot
    # requirements set for the DAEMON, then `<repo> --no-deps` (the deliberate
    # lean/heavy boundary this project's own installer draws — never widened
    # here; CUDA torch in a no-GPU container is the exact trap that boundary
    # exists to avoid). Neither leg installs the `dev` extra (pytest and the
    # rest of the test-tier set), so a session that goes on to run this
    # repo's tests hits a bare ImportError with no pointer back to a fix.
    # Doc/remediation route, not an auto-install: this agent-klabauter checkout has no
    # standing to widen ANOTHER repo's declared install boundary, and the
    # right extra/index for a given test tier is that repo's call, not ours.
    remediation_cmd = (
        f"{sys.executable} -m pip install --user "
        "--extra-index-url https://download.pytorch.org/whl/cpu "
        f"-e {rag_root}[dev]"
    )
    report.rag_install["post_boot_test_deps_remediation"] = remediation_cmd
    _safe_print(
        "[cloud_setup] "
        f"{RETRIEVAL_REPO_SLUG} was installed --no-deps (lean boundary, by design) — "
        "its test/dev dependencies (pytest, ...) are NOT installed. To run its "
        f"tests, install them post-boot with CPU torch:\n  {remediation_cmd}"
    )


CLOUD_PREBOOT_TIMEOUT_S = 900
CLOUD_PREBOOT_LOG_DIR = Path("/root")  # abs-path-ok: single-host cloud VM entrypoint (module docstring)


def declared_cloud_preboot(checkout: Path) -> "dict | str | None":
    """The checkout's top-level ``cloud_preboot`` declaration from its install
    manifest: ``{"argv": [...], "env": {...}}``, an error string when malformed,
    None when undeclared. Addons that example-retrieval-repo's own installer runs declare
    under ``example_retrieval_repo_addon`` instead and are not seen here."""
    manifest = checkout / "docs" / "install" / "agent-install-manifest.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    decl = data.get("cloud_preboot") if isinstance(data, dict) else None
    if decl is None:
        return None
    argv, env = (decl.get("argv"), decl.get("env", {})) if isinstance(decl, dict) else (None, None)
    if (
        not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv)
        or not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())
    ):
        return "cloud_preboot must be {argv: [str, ...] (non-empty), env: {str: str}}"
    return {"argv": argv, "env": env}


def run_declared_cloud_preboots(report: Report) -> None:
    """Run each registered ``repos.*`` checkout's manifest-declared ``cloud_preboot``.

    Selection is the manifest declaration alone, never a repo name. cwd is the
    checkout; ``{python}`` and ``{repo_root}`` are substituted in argv and env
    values. One checkout's failure never stops the rest; a failing step keeps
    its combined output in a named log and the step raises at the end.
    """
    roots: dict[str, Path] = {}
    located = [Path(root) for root in report.rag_roots.values() if root]
    for path in [*mounted_sibling_checkouts().values(), *located]:
        if path.is_dir():
            roots.setdefault(str(path.resolve()), path)
    results: list[dict] = []
    report.cloud_preboots = results
    failed: list[str] = []
    for checkout in sorted(roots.values(), key=lambda p: p.name):
        decl = declared_cloud_preboot(checkout)
        if decl is None:
            continue
        entry: dict = {"repo": checkout.name}
        results.append(entry)
        if isinstance(decl, str):
            entry["error"] = decl
            failed.append(checkout.name)
            continue
        subs = {"{python}": sys.executable, "{repo_root}": str(checkout)}

        def _sub(value: str) -> str:
            for token, replacement in subs.items():
                value = value.replace(token, replacement)
            return value

        argv = [_sub(a) for a in decl["argv"]]
        env = {**os.environ, **{k: _sub(v) for k, v in decl["env"].items()}}
        entry["argv"] = argv
        try:
            proc = subprocess.run(
                argv, cwd=str(checkout), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, timeout=CLOUD_PREBOOT_TIMEOUT_S, stdin=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
            failed.append(checkout.name)
            continue
        entry["exit_code"] = proc.returncode
        _safe_print(proc.stdout.rstrip())
        if proc.returncode != 0:
            _keep_failed_output(CLOUD_PREBOOT_LOG_DIR / f"{checkout.name}-cloud-preboot.log", proc.stdout, entry)
            failed.append(checkout.name)
    if failed:
        raise RuntimeError("cloud_preboot failed: " + ", ".join(failed) + f" (see report.cloud_preboots)")


def _fold_install_timing_into_report(rag_root: Path, report: Report) -> None:
    """Fold `<rag_root>/.<slug>/install-timing.json` into `report.rag_install["timing"]`
    as sub-steps of the cloud-install step, if the installer left one.

    Tolerant, not asserted: the file is example-retrieval-repo's own (example-retrieval-repo#3cec1bea),
    an older checkout simply does not write it, and a malformed one must not turn
    a successful install into a failed step. Both cases are recorded as a
    detail string rather than raised.
    """
    timing_path = rag_root / f".{RETRIEVAL_REPO_SLUG}" / "install-timing.json"
    if not timing_path.is_file():
        report.rag_install["timing"] = f"absent: {timing_path} not found"
        return
    try:
        data = json.loads(timing_path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001 - a malformed timing file is recorded, not fatal
        report.rag_install["timing"] = f"unreadable ({type(e).__name__}: {e}): {timing_path}"
        return
    report.rag_install["timing"] = data
    report.rag_install["timing_source"] = str(timing_path)


def _mounted_github_checkouts(report: Report) -> list[tuple[Path, str]]:
    """Every checkout under `retrieval_search_roots()` with a GitHub `origin`
    remote, as `(checkout_dir, "owner/name")` pairs.

    Walks ALL search roots, not just the first that yields a hit (unlike
    `_resolve_rag_project_root`, which picks one project to install against):
    a bundle pull is advisory per-repo, so every mounted repo gets its own
    attempt rather than only the one chosen as the daemon's project root.
    Skips a directory this script itself clones (`CLONES`) UNLESS it is also
    the resolved example-retrieval-repo checkout — the retrieval repo's own bundle is a
    legitimate pull target, the coordinator/engine clones are not.
    """
    own_clone_dirs = {Path(c["dest"]).resolve() for c in CLONES.values()}
    rag_root = None
    resolved = report.rag_roots.get(RETRIEVAL_REPO_SLUG)
    if resolved:
        rag_root = Path(resolved).resolve()
    seen: set[Path] = set()
    found: list[tuple[Path, str]] = []
    for root in retrieval_search_roots():
        if not root.is_dir():
            continue
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for cand in children:
            if not cand.is_dir() or not (cand / ".git").exists():
                continue
            resolved_cand = cand.resolve()
            if resolved_cand in seen:
                continue
            if resolved_cand in own_clone_dirs and resolved_cand != rag_root:
                continue
            seen.add(resolved_cand)
            owner_repo = _github_owner_repo(cand)
            if owner_repo:
                found.append((cand, owner_repo))
    return found


def _github_owner_repo(checkout: Path) -> str | None:
    """`"owner/name"` for `checkout`'s `origin` remote, or None when it has
    none or the remote is not GitHub."""
    try:
        result = subprocess.run(
            ["git", "-C", str(checkout), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:  # noqa: BLE001 - no origin resolvable is not fatal here
        return None
    if result.returncode != 0:
        return None
    url = result.stdout.strip()
    match = re.search(r"github\.com[:/]+([^/]+)/(.+?)(?:\.git)?/?$", url)
    if not match:
        return None
    return f"{match.group(1)}/{match.group(2)}"


#: Wall-clock ceiling for one `pull-repo-bundle` invocation after boot.
RAG_BUNDLE_PULL_TIMEOUT_S = 600
#: Ceiling for ALL pre-launch pulls together: they share the platform's setup-script budget
#: with the install, and what does not land here is pulled again by the readiness worker.
RAG_BUNDLE_BOOT_BUDGET_S = 120
#: trap: the read profile cannot query vectors, and they are most of a bundle's bytes.
RAG_BUNDLE_LAYERS = "structural,graph,scip,nav"

INDEX_READY = "ready"
#: The repo was readable and publishes no index. The only state a local build may answer.
INDEX_NOT_PUBLISHED = "no_published_index"
INDEX_FAILED = "failed"
#: `land.verdict` values after which an index stands under the root.
_INDEX_IN_PLACE = frozenset(
    {"landed", "local_index_present", "local_index_newer", "local_index_diverged", "vectors_filled"}
)


def pull_index_argv(cli: "str | Path", root: str, owner_repo: str, *, replace: bool = False) -> list[str]:
    return [
        sys.executable, str(cli), "pull-repo-bundle", "--project-root", root, "--repo", owner_repo,
        "--layers", RAG_BUNDLE_LAYERS, "--no-roll-forward", "--json", *(["--replace"] if replace else []),
    ]


def register_index_argv(cli: "str | Path", root: str) -> list[str]:
    """invariant: a landed index answers no query until its root is registered."""
    return [sys.executable, str(cli), "index", "--project-root", root, "--register-only"]


def pull_outcome(returncode: int, output: str) -> dict:
    """What one `pull-repo-bundle --json` run did: `state`, plus `commit` or `reason`.

    trap: exit 3 covers "nothing is published", "the repo could not be read" and "a published
    index did not land". Only the report's `recovery_action` tells them apart.
    """
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    land = None
    for line in reversed(lines):
        if line.startswith("{"):
            try:
                land = json.loads(line).get("land")
            except (ValueError, AttributeError):
                continue
            if isinstance(land, dict):
                break
            land = None
    if land is None:
        return {"state": INDEX_FAILED, "reason": f"exit {returncode}: {(lines or ['no output'])[-1][:400]}"}
    why = "; ".join(str(detail) for _sha, detail in land.get("reasons") or [])[:600]
    if land.get("verdict") in _INDEX_IN_PLACE and returncode in (0, 2):
        done = {"state": INDEX_READY, "verdict": land["verdict"], "commit": land.get("commit_sha")}
        return {**done, "note": why} if why else done
    state = INDEX_NOT_PUBLISHED if land.get("recovery_action") == "publish_index" else INDEX_FAILED
    reason = why or f"exit {returncode}: verdict {land.get('verdict')}"
    return {"state": state, "verdict": land.get("verdict"), "reason": reason}


def _run_retrieval_cli(argv: list[str], timeout: float) -> "subprocess.CompletedProcess":
    return subprocess.run(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def land_published_index(cli: Path, checkout: Path, owner_repo: str, timeout: float) -> dict:
    """Pull `checkout`'s published index and register the root, so the daemon answers for it.

    `--replace`: before launch the store holds nothing but what the installer's own daemon
    boot left, and that must not read as an index worth keeping.
    """
    started = time.monotonic()
    try:
        pulled = _run_retrieval_cli(pull_index_argv(cli, str(checkout), owner_repo, replace=True), timeout)
        outcome = pull_outcome(pulled.returncode, pulled.stdout)
        if outcome["state"] == INDEX_READY:
            registered = _run_retrieval_cli(register_index_argv(cli, str(checkout)), timeout)
            if registered.returncode != 0:
                outcome = {
                    "state": INDEX_FAILED,
                    "reason": f"the index landed but registering the root exited {registered.returncode}: "
                    f"{_output_tail(registered.stdout)[-400:]}",
                }
    except subprocess.TimeoutExpired:
        outcome = {"state": INDEX_FAILED, "reason": f"did not finish in {timeout:.0f}s"}
    except OSError as exc:
        outcome = {"state": INDEX_FAILED, "reason": f"{type(exc).__name__}: {exc}"}
    outcome["root"] = str(checkout)
    outcome["elapsed_s"] = round(time.monotonic() - started, 1)
    return outcome


def land_example_retrieval_repo_repo_bundle(report: Report) -> None:
    """Pull each mounted repo's published structural-index bundle BEFORE
    anything can start the retrieval daemon.

    example-retrieval-repo-em#2026-09-29 (`state/cross-repo/inbox/2026-09-29-example-retrieval-repo-
    em-cloud-setup-pull-bundle-before-daemon.md`): a session boots with the
    daemon holding the store before a bundle can land, so the pull must run
    from THIS process and before `arm_retrieval_connect_helper` bakes in the daemon-start argv.
    Ordering pinned by `scripts/tests/test_cloud_setup_step_order.py`.

    One failure does not stop the loop. Each repo's outcome is recorded
    individually (`pull_outcome`), and the step raises at the end naming every
    repo whose published index did not land. A repo that publishes none is
    recorded as that and fails nothing. The session-start hook
    (`register_index_hook`) retries the failures; it never answers one with a local build.

    external-constraint: a cloud setup script has no GitHub credentials (only the
    session's tool shells get them), so a private repo's pull fails here with a 403.

    invariant: gated on the installer having run to an end, not on its verdict.
    The pull needs the installed packages, not a healthy daemon.

    Also sets `PROJECT_RAG_FOCUS_REPO` in the settings.json env block this
    script writes for the session — to the `repos.*` MACHINE-LOCAL KEY naming
    the project root the install used (`_resolve_rag_project_root`), never a
    filesystem path: example-retrieval-repo's `boot_fallback_ambiguous` resolver
    (`example_retrieval_repo_mcp/audit.py :: _resolve_focus_repo`) requires the `repos.`
    key shape and reports `focus_repo_unknown` for a bare path, which is
    worse than leaving the var unset. Left unset when no key this script
    registered names that root (`_focus_repo_machine_local_key`). A value
    already in this process's environment wins verbatim, list included. Unset,
    three-plus mounted repos leave example-retrieval-repo's tools answering
    `boot_fallback_ambiguous` (memo, "Also noted").
    """
    if retrieval_half_skipped(report):
        print("[cloud_setup] repo bundle pull: skipped — retrieval half not installed.")
        return
    rag_root = report.rag_roots.get(RETRIEVAL_REPO_SLUG)
    install = report.rag_install
    if not rag_root or install is None or install.get("exit_code") is None:
        report.rag_bundle_pull = {"skipped": "the retrieval install did not run to an end"}
        print("[cloud_setup] repo bundle pull: skipped — retrieval install did not run to an end.")
        return
    cli = Path(rag_root) / f"{RETRIEVAL_MODULE_PREFIX}_cli.py"
    if not cli.is_file():
        report.rag_bundle_pull = {"skipped": f"{cli} not found"}
        print(f"[cloud_setup] repo bundle pull: skipped — {cli} not found.")
        return

    outcomes: dict[str, dict] = {}
    deadline = time.monotonic() + RAG_BUNDLE_BOOT_BUDGET_S
    for checkout, owner_repo in _mounted_github_checkouts(report):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            outcomes[owner_repo] = {
                "state": INDEX_FAILED, "root": str(checkout),
                "reason": f"not tried: the {RAG_BUNDLE_BOOT_BUDGET_S}s pre-launch budget was spent",
            }
        else:
            outcomes[owner_repo] = land_published_index(cli, checkout, owner_repo, remaining)
        _safe_print(f"[cloud_setup] published index {owner_repo}: {outcomes[owner_repo]}")
    report.rag_bundle_pull = outcomes or {"skipped": "no mounted checkout has a GitHub origin"}
    _write_session_focus(report)
    failed = [f"{name} ({o['reason']})" for name, o in outcomes.items() if o["state"] == INDEX_FAILED]
    if failed:
        raise RuntimeError("published index not landed before launch: " + "; ".join(failed))


def _write_session_focus(report: Report) -> None:
    preset = (os.environ.get(SESSION_FOCUS_ENV) or "").strip()
    if preset:
        # A launcher-declared focus (possibly a comma-separated list) is the
        # operator's choice; the install root is only a fallback default.
        _set_plugin_settings_env(SESSION_FOCUS_ENV, preset, report)
        return
    focus_root = report.rag_install.get("project_root") if report.rag_install else None
    focus_key = _focus_repo_machine_local_key(focus_root, report) if focus_root else None
    if focus_key:
        _set_plugin_settings_env(SESSION_FOCUS_ENV, focus_key, report)
    elif focus_root:
        print(
            "[cloud_setup] session focus: no registered repos.* key names "
            f"{focus_root!r} — leaving {SESSION_FOCUS_ENV} unset rather than write a "
            "path example-retrieval-repo's resolver cannot use."
        )


WORK_TARGET_SCRIPT = "rag_work_target_index.py"


def work_target_script(report: Report) -> Path | None:
    """The readiness worker on disk: beside this file in a checkout, else in the engine checkout.

    The documented bootstrap curls `cloud_setup.py` alone into `/root`, so the sibling is
    absent there and the engine checkout's `scripts/` copy is the one that exists. None when
    neither does: nothing may then name a path to it.
    """
    for candidate in (
        Path(__file__).resolve().parent / WORK_TARGET_SCRIPT,
        Path(report.engine_root or ENGINE_CURRENT_LINK) / "scripts" / WORK_TARGET_SCRIPT,
    ):
        if candidate.is_file():
            return candidate
    return None


def start_work_target_indexing(report: Report) -> None:
    """Start `rag_work_target_index.py` detached for what boot did not finish.

    Targets are the work targets (`SESSION_FOCUS_ENV`, else the focus key
    `land_example_retrieval_repo_repo_bundle` wrote) plus every other mounted repo
    with a boot outcome. Only a work target that publishes no index reaches the
    worker. The readiness file is written here, synchronously and for every repo,
    so a session that reads it before the worker's first write still finds a verdict.

    trap: a failed pull is recorded, never handed to the worker. It would inherit this
    process's missing GitHub credentials, and hold the verdict at "indexing" through
    retries that cannot succeed while a session shell could land the index at once.
    """
    if retrieval_half_skipped(report) or not report.rag_install or report.rag_install.get("exit_code") is None:
        report.rag_work_targets = {"skipped": "retrieval install did not run to an end"}
        return
    script = work_target_script(report)
    if script is None:
        report.rag_work_targets = {"error": f"{WORK_TARGET_SCRIPT} is in neither this file's dir nor the engine checkout"}
        return
    _scripts_dir = str(script.parent)
    if _scripts_dir not in sys.path:
        sys.path.insert(0, _scripts_dir)
    try:
        import rag_work_target_index as worker
    except ImportError as exc:
        report.rag_work_targets = {"error": f"import rag_work_target_index failed: {exc}"}
        return

    raw = os.environ.get(SESSION_FOCUS_ENV) or (report.session_focus_env or {}).get(SESSION_FOCUS_ENV)
    focus = worker.parse_targets(raw)
    landed = {
        _focus_repo_machine_local_key(outcome["root"], report) or sibling_repo_key(Path(outcome["root"]).name): outcome
        for outcome in (report.rag_bundle_pull or {}).values()
        if isinstance(outcome, dict)
    }
    every = [*focus, *(key for key in landed if key not in focus)]
    if not every:
        report.rag_work_targets = {"skipped": f"no work target: {SESSION_FOCUS_ENV} unset"}
        return
    rag_root = report.rag_roots.get(RETRIEVAL_REPO_SLUG)
    known = {
        **{k: v for k, v in report.machine_local_keys.items() if isinstance(v, str) and Path(v).is_dir()},
        **{key: outcome["root"] for key, outcome in landed.items()},
    }
    malformed = worker.malformed_targets(every)
    roots = worker.resolve_roots([key for key in every if key not in malformed], known)
    # invariant: the worker refuses a list holding one target it cannot resolve, so only resolved
    # keys reach it; the rest are recorded here.
    unresolved = [key for key in every if not roots.get(key)]
    every = [key for key in every if roots.get(key)]
    if not every:
        report.rag_work_targets = {"skipped": "no work target names a checkout", "unresolved": unresolved}
        return
    status = worker.initial_status({key: roots[key] for key in every}, rag_root)
    for key, outcome in landed.items():
        if roots.get(key) and (outcome["state"] != INDEX_NOT_PUBLISHED or key not in focus):
            status["targets"][key].update(outcome)
    worker.write_status(status)
    keys = [key for key in every if status["targets"][key]["state"] == "queued"]
    if not keys:
        report.rag_work_targets = {
            "targets": every, "unresolved": unresolved, "status_file": str(worker.STATUS_PATH), "worker": "not needed",
        }
        return
    worker.LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(worker.LOG_PATH, "ab") as log:
        proc = subprocess.Popen(  # popup-intentional-last-resort: Linux-only cloud bootstrap
            [sys.executable, str(Path(worker.__file__).resolve()), ",".join(keys)],
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    report.rag_work_targets = {
        "targets": keys,
        "unresolved": unresolved,
        "pid": proc.pid,
        "status_file": str(worker.STATUS_PATH),
        "log": str(worker.LOG_PATH),
    }


UE_RETRIEVAL_SCRIPT = "rag_ue_retrieval_install.py"
_UNREAL_DESCRIPTOR_SUFFIXES = (".uproject", ".uplugin")
_UNREAL_SCAN_DEPTH = 4
_UNREAL_SCAN_MAX_DIRS = 4000


def ue_retrieval_script(report: Report) -> Path | None:
    """The UE retrieval worker on disk, by `work_target_script`'s two rungs."""
    for candidate in (
        Path(__file__).resolve().parent / UE_RETRIEVAL_SCRIPT,
        Path(report.engine_root or ENGINE_CURRENT_LINK) / "scripts" / UE_RETRIEVAL_SCRIPT,
    ):
        if candidate.is_file():
            return candidate
    return None


def _holds_unreal_descriptor(root: Path) -> bool:
    """True when `root` carries an Unreal project or plugin descriptor within
    `_UNREAL_SCAN_DEPTH` levels. Bounded: dot directories are skipped and the
    walk stops after `_UNREAL_SCAN_MAX_DIRS` directories."""
    pending = [(root, 1)]
    visited = 0
    while pending and visited < _UNREAL_SCAN_MAX_DIRS:
        directory, depth = pending.pop()
        visited += 1
        try:
            children = list(directory.iterdir())
        except OSError:
            continue
        for child in children:
            if child.name.startswith("."):
                continue
            if child.suffix in _UNREAL_DESCRIPTOR_SUFFIXES and child.is_file():
                return True
            if depth < _UNREAL_SCAN_DEPTH and child.is_dir() and not child.is_symlink():
                pending.append((child, depth + 1))
    return False


def ue_addon_checkout(report: Report) -> Path | None:
    """The UE addon checkout this run resolved or finds mounted, or None."""
    resolved = report.rag_roots.get(RETRIEVAL_UE_ADDON_SLUG)
    if resolved and Path(resolved).is_dir():
        return Path(resolved)
    mounted = mounted_sibling_checkouts().get(MACHINE_LOCAL_REPO_KEYS[RETRIEVAL_UE_ADDON_SLUG])
    return mounted or locate_existing_checkout(RETRIEVAL_UE_ADDON_SLUG)


def ue_retrieval_need(report: Report) -> "list[str]":
    """Why this container needs Unreal retrieval, one reason per repo: the UE
    addon checkout itself, and every mounted checkout that carries an Unreal
    project or plugin (a UE-kind work target is one). Empty when none does."""
    addon = ue_addon_checkout(report)
    reasons = [f"{RETRIEVAL_UE_ADDON_SLUG} is on this box"] if addon else []
    for key, path in sorted(mounted_sibling_checkouts().items()):
        if addon is not None and path.resolve() == addon.resolve():
            continue
        if _holds_unreal_descriptor(path):
            reasons.append(f"{key} carries an Unreal project or plugin")
    return reasons


def start_ue_retrieval_install(report: Report) -> None:
    """Start `rag_ue_retrieval_install.py` detached when a mounted repo needs
    Unreal retrieval.

    invariant: not gated on the retrieval host's install verdict. The addon's
    hydrating install provisions itself against the host interpreter and records
    why it failed; a host install this run moved to the background is named to
    the worker (`after_pid`), which waits for it. A run already in flight is
    left alone. The readiness file is written here, synchronously, so a session
    that reads it before the worker's first write still finds a verdict.
    """
    reasons = ue_retrieval_need(report)
    if not reasons:
        report.ue_retrieval = {"skipped": "no mounted repo needs Unreal retrieval"}
        return
    script = ue_retrieval_script(report)
    if script is None:
        report.ue_retrieval = {
            "needed_because": reasons,
            "error": f"{UE_RETRIEVAL_SCRIPT} is in neither this file's dir nor the engine checkout",
        }
        return
    _scripts_dir = str(script.parent)
    if _scripts_dir not in sys.path:
        sys.path.insert(0, _scripts_dir)
    try:
        import rag_ue_retrieval_install as ue_worker
    except ImportError as exc:
        report.ue_retrieval = {"needed_because": reasons, "error": f"import rag_ue_retrieval_install failed: {exc}"}
        return

    addon = ue_addon_checkout(report)
    if addon is None:
        ue_worker.write_status(ue_worker.blocked_status(reasons))
        report.ue_retrieval = {
            "needed_because": reasons,
            "blocked": f"no {RETRIEVAL_UE_ADDON_SLUG} checkout to install from",
            "status_file": str(ue_worker.STATUS_PATH),
        }
        return
    in_flight = ue_worker.lock_holder()
    if in_flight is not None:
        report.ue_retrieval = {
            "needed_because": reasons,
            "in_flight": in_flight,
            "status_file": str(ue_worker.STATUS_PATH),
            "log": str(ue_worker.LOG_PATH),
        }
        return
    rag_root = report.rag_roots.get(RETRIEVAL_REPO_SLUG)
    steps = ue_worker.plan(str(addon), rag_root, ue_worker.engine_version(str(addon)))
    status = ue_worker.initial_status(str(addon), rag_root, steps, ue_worker.read_status())
    status["needed_because"] = reasons
    deferred = ((report.rag_install or {}).get("deferred") or {}).get("pid")
    if isinstance(deferred, int):
        status["after_pid"] = deferred
    ue_worker.write_status(status)
    ue_worker.LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(ue_worker.LOG_PATH, "ab") as log:
            proc = subprocess.Popen(
                [sys.executable, str(Path(ue_worker.__file__).resolve()), "--run"],
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    except OSError as exc:
        for entry in status["steps"].values():
            if entry["state"] == "queued":
                entry.update(state="failed", reason=f"the install worker could not start: {exc}")
        ue_worker.write_status(status)
        raise
    report.ue_retrieval = {
        "needed_because": reasons,
        "pid": proc.pid,
        "status_file": str(ue_worker.STATUS_PATH),
        "log": str(ue_worker.LOG_PATH),
    }


def _focus_repo_machine_local_key(project_root: str, report: Report) -> str | None:
    """The `repos.*` machine-local key that names `project_root`, or None.

    example-retrieval-repo's own `boot_fallback_ambiguous` resolver
    (`example_retrieval_repo_mcp/audit.py :: _resolve_focus_repo` / `_resolve_repo_key`)
    requires `PROJECT_RAG_FOCUS_REPO` to be a `repos.` machine-local key —
    the value it then resolves through machine-local and `projects.json` — NOT
    a filesystem path. A path gets `focus_repo_unknown`, worse than leaving
    the var unset. So this reuses the exact keys THIS script already wrote
    into `report.machine_local_keys` (`seed_trust_anchor_keys`,
    `register_machine_local_repo_keys`) rather than deriving a new one: only a
    key this process itself registered is guaranteed resolvable the same way
    by a session's own `machine-local get`.
    """
    try:
        target = Path(project_root).resolve()
    except OSError:
        return None
    for key, value in report.machine_local_keys.items():
        if not key.startswith("repos."):
            continue
        if not isinstance(value, str) or not value:
            continue
        try:
            if Path(value).resolve() == target:
                return key
        except OSError:
            continue
    return None


def _set_plugin_settings_env(key: str, value: str, report: Report) -> None:
    """Merge one `env.KEY` write into the claude-home settings.json, the same
    file and merge discipline `register_plugin_settings` uses.

    Best-effort: an unreadable existing file is recorded rather than raised —
    this step's own value (the repo-bundle pull) must not be lost because the
    settings file the daemon-focus var also wants happens to be malformed.
    """
    try:
        claude_home = _claude_home()
        claude_home.mkdir(parents=True, exist_ok=True)
        settings_path = claude_home / "settings.json"
        settings = json.loads(settings_path.read_text()) if settings_path.exists() else {}
        if not isinstance(settings, dict):
            settings = {}
        env_block = settings.setdefault("env", {})
        env_block[key] = value
        _atomic_write_json(settings_path, settings)
        report.session_focus_env = {key: value}
        print(f"[cloud_setup] session focus: env.{key}={value!r}")
    except Exception as e:  # noqa: BLE001 - advisory write, never fatal
        report.session_focus_env = {"error": f"{type(e).__name__}: {e}"}


def _claude_json_path() -> Path:
    """`$HOME/.claude.json` — the MCP config surface, a SIBLING of `.claude/`.

    Derived from `_claude_home()` so both resolve from the same base (and so a
    doubled CLAUDE_HOME is refused here too, rather than silently verifying a
    file no session reads).
    """
    return _claude_home().parent / ".claude.json"


def _expected_daemon_url(rag_root: Path) -> tuple[str | None, str]:
    """The daemon URL the MCP entry must carry, DERIVED from the example-retrieval-repo
    checkout's own `example_retrieval_repo_mcp/http_config.py`.

    Returns ``(url_or_None, source_description)``.

    The contract names that module as the port's truth source and says the
    registration URL and the spawned daemon must agree; a port copied into this
    file would be a second declaration that agrees only until someone moves the
    port. The module is loaded BY PATH, not imported as part of its package: it
    is stdlib-only, so this works on an interpreter that carries none of
    example-retrieval-repo's dependencies — which is exactly the interpreter running here.
    """
    config_path = rag_root / f"{RETRIEVAL_MODULE_PREFIX}_mcp" / "http_config.py"
    if not config_path.is_file():
        return None, f"{config_path} not found"
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location("_cloud_setup_http_config", config_path)
        if spec is None or spec.loader is None:
            return None, f"{config_path} could not be loaded as a module"
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        host = getattr(module, f"{RETRIEVAL_MODULE_PREFIX.upper()}_HTTP_HOST")
        port = getattr(module, f"{RETRIEVAL_MODULE_PREFIX.upper()}_HTTP_PORT")
    except Exception as e:  # noqa: BLE001 - an unreadable truth source is a recorded miss
        return None, f"{config_path} did not yield host/port: {type(e).__name__}: {e}"
    return f"http://{host}:{port}/mcp", str(config_path)


#: The retrieval daemon's loopback endpoint. Example-retrieval-repo's own
#: ``example_retrieval_repo_mcp/http_config.py`` is the truth source for the port; this
#: default is what a registration written BEFORE that checkout exists must
#: assume, and `verify_mcp_registration` re-derives from the checkout and
#: records a mismatch once it lands.
RETRIEVAL_MCP_DEFAULT_URL = "http://127.0.0.1:8767/mcp"

#: The servers a session registers, each at <url>/<name>. index-builder is registered by hand only.
RETRIEVAL_MCP_SERVERS = ("this-repo", "reference-library")

#: Claude Code gives a headersHelper 10 s, fixed, and runs it before every
#: connect (code.claude.com/docs/en/mcp § dynamic headers). The wait stays well
#: inside that so interpreter start and the final print never get cut off; a
#: killed helper would cost the connect it exists to rescue.
CONNECT_HELPER_WAIT_S = 7.0


def _connect_helper_path() -> Path:
    """Where the headersHelper lives: beside `.claude.json`, so the file the
    entry names survives the snapshot along with the entry itself."""
    return _claude_home() / f"{RETRIEVAL_REPO_SLUG}-connect-helper.py"


def _connect_helper_source(url: str, start_argv: list[str] | None) -> str:
    """The exact text of the headersHelper script.

    Self-contained: Claude Code runs it standalone, so
    every value is a literal interpolated here. With ``start_argv`` None (the
    checkout is not resolved yet) it only probes and prints ``{}``; so does an
    argv whose script (``argv[1]``) is not on disk when the helper runs.

    Traps the generated script guards:
      - stdout carries exactly ``{}``. The daemon child gets no inherited
        stdout, or Claude Code would wait on the pipe for the daemon's lifetime.
      - the child is a new session, so it outlives the helper.
      - the port probe comes first: every reconnect re-runs the helper, and a
        live daemon must cost one connect, not a spawn.
    """
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    host, port = parts.hostname, parts.port
    return (
        "#!/usr/bin/env python3\n"
        f'"""headersHelper for mcpServers {", ".join(RETRIEVAL_MCP_SERVERS)}, generated by\n'
        "scripts/cloud_setup.py :: arm_retrieval_connect_helper. Do not hand-edit.\n"
        "\n"
        "Claude Code runs this before its one connect to the daemon. Start the\n"
        "daemon if the port is closed, wait a bounded time for it, print {}.\n"
        '"""\n'
        "import os, socket, subprocess, sys, time\n"
        "\n"
        f"HOST, PORT = {host!r}, {port!r}\n"
        f"START_ARGV = {start_argv!r}\n"
        f"WAIT_S = {CONNECT_HELPER_WAIT_S!r}\n"
        "LOG = os.path.splitext(os.path.abspath(__file__))[0] + '.log'\n"
        "\n"
        "def port_open():\n"
        "    try:\n"
        "        socket.create_connection((HOST, PORT), timeout=0.25).close()\n"
        "        return True\n"
        "    except OSError:\n"
        "        return False\n"
        "\n"
        "# The pre-boot argv names the deterministic clone path before any clone\n"
        "# exists; until that file lands the helper stays probe-only.\n"
        "if START_ARGV and os.path.isfile(START_ARGV[1]) and not port_open():\n"
        "    try:\n"
        "        with open(LOG, 'ab') as log:\n"
        "            subprocess.Popen(START_ARGV, stdin=subprocess.DEVNULL, stdout=log,\n"
        "                             stderr=subprocess.STDOUT, start_new_session=True)\n"
        "        deadline = time.monotonic() + WAIT_S\n"
        "        while time.monotonic() < deadline and not port_open():\n"
        "            time.sleep(0.1)\n"
        "    except OSError as e:\n"
        "        sys.stderr.write(f'daemon start failed: {e}\\n')\n"
        "\n"
        "sys.stdout.write('{}')\n"
    )


def _write_connect_helper(start_argv: list[str] | None, url: str) -> Path:
    path = _connect_helper_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".py.tmp")
    tmp.write_text(_connect_helper_source(url, start_argv), encoding="utf-8", newline="\n")
    tmp.chmod(0o755)
    tmp.replace(path)
    return path


def register_retrieval_mcp_entry(report: Report) -> None:
    """Write the `RETRIEVAL_MCP_SERVERS` entries into ``$HOME/.claude.json``, always.

    THIS STEP HAS NO DEPENDENCIES AND MUST NOT ACQUIRE ANY. An entry is a
    pointer to a loopback URL, not a reference to code: nothing about writing it
    requires the repository to be present, cloned, installed, or reachable. That
    matters because the registration is the one half a session CANNOT repair —
    `mcpServers` is read once at startup.

    Trap: Claude Code connects to an http entry at launch and gives up after a
    few refused retries, and nothing this module spawns survives the snapshot
    (module docstring, fact 1). So the entry carries a ``headersHelper``:
    Claude Code runs it in the session container before connecting, and it
    starts the daemon there (example-retrieval-repo#96). This step arms the helper with
    `_preboot_start_argv` — the deterministic clone path, guarded at helper run
    time by the script's existence — because the harness connects once, and a
    probe-only helper at that moment means no example-retrieval-repo tools all session.
    `arm_retrieval_connect_helper` re-bakes the argv from the resolved checkout. The entry stays ``type: http`` (PM ruling).

    So this runs BEFORE the clone steps and independently of whether they
    succeed. An environment whose private checkout could not be fetched still
    gets a correct registration, with no second pass over the config.

    Merged, never replaced: Claude Code may have written this file already.
    """
    start_argv = _preboot_start_argv()
    _write_connect_helper(start_argv, RETRIEVAL_MCP_DEFAULT_URL)
    report.connect_helper = {
        "path": str(_connect_helper_path()),
        "start_argv": start_argv,
        "url": RETRIEVAL_MCP_DEFAULT_URL,
    }
    config_path, entries, read_error = _merge_retrieval_entries(RETRIEVAL_MCP_DEFAULT_URL, replace=True)
    report.mcp_entry_written = {"config_path": str(config_path), "entries": entries}
    if read_error:
        report.mcp_entry_written["read_error"] = read_error
    for name, entry in entries.items():
        print(f"[cloud_setup] MCP entry registered: {name} -> {entry['url']}")


def _preboot_start_argv() -> list[str]:
    """The daemon-start argv written before any checkout is resolved.

    Points at the clone path `locate_or_clone_repo` lands under the first
    session source root, against the single mounted checkout if there is one,
    else example-retrieval-repo itself. Filesystem reads only: this runs on the setup hot
    path.
    """
    clone = SESSION_SOURCE_ROOTS[0] / RETRIEVAL_REPO_SLUG
    ensure = clone / f"{RETRIEVAL_MODULE_PREFIX}_scripts" / f"ensure_{RETRIEVAL_MODULE_PREFIX}_server.py"
    project_root = clone
    for root in retrieval_search_roots():
        if not root.is_dir():
            continue
        checkouts = [c for c in sorted(root.iterdir()) if c.is_dir() and (c / ".git").exists()]
        if checkouts:
            if len(checkouts) == 1:
                project_root = checkouts[0]
            break
    return [sys.executable, str(ensure), "--project-root", str(project_root)]


def _connect_helper_command() -> str:
    return shlex.join([sys.executable, str(_connect_helper_path())])


def _merge_retrieval_entries(url: str | None, *, replace: bool) -> tuple[Path, dict, str | None]:
    """Write one ``mcpServers`` entry per `RETRIEVAL_MCP_SERVERS` name into ``.claude.json``, each with the
    connect helper: whole (``replace``), or merged over an http entry already there. ``url`` is the daemon's base
    MCP url; None keeps an existing entry's own. The older single entry is dropped, and every other key is kept.

    trap: Claude Code runs a ``headersHelper`` only for an http entry, so any other type is
    replaced, not merged into.

    Returns the config path, the entries, and the read error of an unreadable file, which is replaced.
    """
    config_path = _claude_json_path()
    data: dict = {}
    read_error = None
    try:
        if config_path.exists():
            data = json.loads(config_path.read_text())
            if not isinstance(data, dict):
                data = {}
    except Exception as e:  # noqa: BLE001 - an unreadable config is replaced, not fatal
        read_error = f"{type(e).__name__}: {e}"
        data = {}
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    servers.pop(RETRIEVAL_REPO_SLUG, None)
    entries = {}
    for name in RETRIEVAL_MCP_SERVERS:
        current = servers.get(name)
        if replace or not isinstance(current, dict) or current.get("type") != "http":
            current = {"type": "http", "url": f"{RETRIEVAL_MCP_DEFAULT_URL}/{name}"}
        entries[name] = {**current, **({"url": f"{url}/{name}"} if url else {}), "headersHelper": _connect_helper_command()}
    servers.update(entries)
    data["mcpServers"] = servers
    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = config_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8", newline="\n")
    tmp.replace(config_path)
    return config_path, entries, read_error


def arm_retrieval_connect_helper(report: Report) -> None:
    """Rewrite the headersHelper with the argv that starts the daemon.

    The argv is example-retrieval-repo's own idempotent ensure path
    (``ensure_project_rag_server.py``: O_EXCL supervisor lock, reap, crash-loop
    breaker), run against the project the install used, so a helper racing
    example-retrieval-repo's SessionStart hook, or the other entry's helper, cannot double-start the daemon. The
    helper's port is re-derived from the checkout's truth source, like
    `verify_mcp_registration`.

    Also re-asserts the http entries: example-retrieval-repo's installer has just written its
    stdio launcher, which never starts the daemon, so after a container restart nothing would.
    """
    if retrieval_half_skipped(report):
        print("[cloud_setup] connect helper: probe-only — retrieval half not installed.")
        return
    rag_root = _resolved_root(RETRIEVAL_REPO_SLUG, report)
    install = report.rag_install
    if install is None or install.get("exit_code") != 0:
        raise RuntimeError(
            f"{RETRIEVAL_REPO_SLUG} cloud install did not succeed; the helper stays probe-only"
        )
    ensure = rag_root / f"{RETRIEVAL_MODULE_PREFIX}_scripts" / f"ensure_{RETRIEVAL_MODULE_PREFIX}_server.py"
    if not ensure.is_file():
        raise FileNotFoundError(f"{ensure} not found — the helper stays probe-only")
    url, _ = _expected_daemon_url(rag_root)
    start_argv = [
        sys.executable,
        str(ensure),
        "--project-root",
        install["project_root"],
    ]
    helper = _write_connect_helper(start_argv, url or RETRIEVAL_MCP_DEFAULT_URL)
    _merge_retrieval_entries(url, replace=False)
    report.connect_helper = {"path": str(helper), "start_argv": start_argv, "url": url}
    print(f"[cloud_setup] connect helper armed: {helper}")


def verify_mcp_registration(report: Report) -> None:
    """Read `~/.claude.json` back OFF DISK and record what a session launched in
    this VM will actually see for each `RETRIEVAL_MCP_SERVERS` entry.

    Never asserts what the installer reported doing: a session reads this file at
    startup and cannot be told afterwards, so the only fact worth recording is
    the one on disk. ``registered`` and the two checks hold only when every
    entry passes. A missing or mismatched entry is a RECORDED verdict, not a
    raise — the coordinator half of this install is still good without it, and
    aborting would trade a retrieval-less session for no session at all.

    ``url_matches_daemon_port`` is the one check that is not cosmetic: an entry
    naming a different port than the daemon binds is a registration that connects
    to nothing, and it looks identical to a healthy one in the config file.
    """
    config_path = _claude_json_path()
    expected_url, port_source = (None, f"{RETRIEVAL_REPO_SLUG} checkout unresolved")
    rag_root = report.rag_roots.get(RETRIEVAL_REPO_SLUG)
    if rag_root:
        expected_url, port_source = _expected_daemon_url(Path(rag_root))
    result = {
        "config_path": str(config_path),
        "registered": False,
        "urls": {},
        "expected_url": expected_url,
        "port_source": port_source,
        "url_matches_daemon_port": False,
        "headers_helper_present": False,
    }
    try:
        data = json.loads(config_path.read_text())
    except Exception as e:  # noqa: BLE001 - absent/unreadable config is a recorded miss
        result["read_error"] = f"{type(e).__name__}: {e}"
        report.mcp_registration = result
        return
    servers = data.get("mcpServers", {})
    entries = {name: servers[name] for name in RETRIEVAL_MCP_SERVERS if isinstance(servers.get(name), dict)}
    result["urls"] = {name: entry.get("url") for name, entry in entries.items()}
    if len(entries) == len(RETRIEVAL_MCP_SERVERS):
        result["registered"] = True
        result["url_matches_daemon_port"] = bool(expected_url) and result["urls"] == {
            name: f"{expected_url}/{name}" for name in entries}
        # Without it a cold session's one connect races a daemon nothing started.
        result["headers_helper_present"] = all(
            entry.get("headersHelper") == _connect_helper_command() for entry in entries.values())
    report.mcp_registration = result
    ok = result["url_matches_daemon_port"] and result["headers_helper_present"]
    verdict = "OK" if ok else "NOT REGISTERED as expected"
    _safe_print(
        f"[cloud_setup] MCP registration: {verdict} "
        f"(entries={result['urls']!r}, expected={expected_url!r}/<name>, port source: {port_source}, "
        f"headersHelper present: {result['headers_helper_present']})"
    )


def _image_default_path() -> str:
    """The PATH a shell on this image is given, read off `/etc/environment`.

    Needed because the cloud dialog's env-var box REPLACES PATH rather than
    extending it: a value composed for that box must carry the image's own
    default explicitly, since nothing survives underneath it.
    """
    fallback = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    try:
        for line in Path("/etc/environment").read_text(encoding="utf-8").splitlines():
            if line.startswith("PATH="):
                value = line[len("PATH=") :].strip().strip('"').strip("'")
                # /etc/environment is not a
                # shell and performs no expansion, so a value written with
                # shell-expansion syntax (e.g. PATH="$PATH:/opt/foo") is unusable
                # verbatim: it puts a literal "$PATH" into the env-var box, which
                # is precisely the failure mode this function exists to prevent.
                if "$" in value:
                    return fallback
                return value or fallback
    except OSError:
        pass
    return fallback


#: Literal candidate dirs for the session-critical binaries, beyond this
#: process' own PATH and `/etc/environment`. An image commonly puts a toolchain
#: on PATH through `/etc/profile.d`, which only a login shell reads — and this
#: script is not one — so `shutil.which` against the inherited PATH can miss a
#: binary that is plainly installed. Named literally rather than harvested from
#: shell fragments: a fragment parser matches any `/`-prefixed token on any line
#: containing `PATH=`, so a comment or an `unset PATH` guard would contribute a
#: directory that was never actually added. `unresolved` below already exists to
#: report a miss as a named gap, so a candidate dir this list doesn't carry
#: degrades honestly rather than being guessed at.
_IMAGE_TOOLCHAIN_DIRS = ("/opt/node22/bin",)


def _image_search_path(default_entries: list[str]) -> str:
    """Where to look for the session-critical binaries, beyond this process' PATH.

    Search order only. What the env-var box must carry is composed separately in
    `resolve_session_path`, which keeps `/etc/environment`'s default as the base.
    `default_entries` is the caller's already-computed `_image_default_path()`
    split, passed in rather than re-derived here.
    """
    # This process' own PATH used to be
    # searched AHEAD of the image default, so a transient directory carried
    # only by whatever bootstrap wrapper launched this script (a venv, a shim
    # dir) could win `shutil.which` and get baked into the durable
    # `env_box_value`. The named toolchain dirs still lead (they are literal,
    # not process-derived, and never transient); the image default comes next
    # so a real installed binary wins over an inherited PATH entry; this
    # process' own PATH is searched LAST, as a fallback for a binary the image
    # itself doesn't carry rather than a preference over what it does.
    own_entries = [p for p in os.environ.get("PATH", "").split(":") if p]
    ordered: list[str] = []
    for candidate in list(_IMAGE_TOOLCHAIN_DIRS) + default_entries + own_entries:
        if candidate not in ordered:
            ordered.append(candidate)
    return ":".join(ordered)


def resolve_session_path(report: Report) -> None:
    """Determine the PATH value the cloud dialog's env-var box must carry.

    That box replaces PATH outright, expands nothing, and strips surrounding
    quotes. A value written as the npm-global-bin-dir-colon-PATH placeholder is therefore stored
    verbatim, leaving no real directory on PATH: `python3` stops resolving and
    every coordinator hook fails open, while the session still boots, still
    loads its plugin and still reads its `CLAUDE.md`, so the only symptom is
    hook output that never appears.

    This resolves the binaries off the image and composes the exact value,
    because the alternative is an operator deriving it by hand from a session
    that has already booted wrong — and `npm prefix -g`, the obvious hand
    derivation, points at whichever node install npm was configured against and
    may carry neither language server.

    NOT a check of the running session's PATH, which is structurally
    unobservable from here: the env-var box does not reach this process.
    """
    found: dict[str, str | None] = {}
    leading: list[str] = []
    default_entries = _image_default_path().split(":")
    search_path = _image_search_path(default_entries)
    for binary in SESSION_PATH_BINARIES:
        resolved = shutil.which(binary, path=search_path)
        found[binary] = resolved
        if resolved is None:
            continue
        parent = str(Path(resolved).parent)
        if parent not in default_entries and parent not in leading:
            leading.append(parent)
    entries = leading + default_entries
    settings_bin = Path(_engine_env()["COORDINATOR_SETTINGS_HOME"]) / "bin"
    settings_bin_absent: str | None = None
    if settings_bin.is_dir():
        entries = [str(settings_bin)] + [e for e in entries if e != str(settings_bin)]
    else:
        settings_bin_absent = str(settings_bin)
    shim_dir_pinned = False
    if SHIM_DIR.is_dir() and str(SHIM_DIR) not in entries:
        entries.append(str(SHIM_DIR))
        shim_dir_pinned = True
    report.session_path = {
        "binaries": found,
        "unresolved": [name for name, path in found.items() if path is None],
        "env_box_value": ":".join(entries),
        "shim_dir_pinned": shim_dir_pinned,
    }
    if settings_bin_absent is not None:
        report.session_path["settings_bin_absent"] = settings_bin_absent


def session_tools_inventory(report: Report) -> None:
    """Record which session-facing tools THIS boot's image actually carries.

    Images drift between boots, so a prior run's report is never carried
    forward. `shutil.which` only, no `--version` spawns. Informational: never
    raises, never gates.
    """
    default_entries = _image_default_path().split(":")
    search_path = _image_search_path(default_entries)
    found = {name: shutil.which(name, path=search_path) for name in SESSION_TOOLS_INVENTORY}
    report.session_tools = {
        "binaries": found,
        "present": sorted(name for name, path in found.items() if path),
        "absent": sorted(name for name, path in found.items() if not path),
    }


def _hook_plane_status_line(report: Report) -> str:
    """`HOOK PLANE: ARMED|UNARMED (delivery: <surface>)` — the literal FIRST line
    of the verdict surface, on every run, healthy or not.

    Read straight off `report.hook_plane` (claude-klabauter#26 (3)): a session
    must be able to see whether the hook plane is armed without going looking,
    and a clean run writing no verdict at all made silence indistinguishable
    from health — the exact failure mode this line exists to end. ARMED means
    everything `assert_hook_plane_armed` requires: at least one delivery
    surface registers hooks and the content root resolves. `hook_plane` absent
    (the probe never ran) reports UNARMED with an `unknown` delivery surface
    rather than silently omitting the line.
    """
    try:
        module = _hook_plane_module()
    except RuntimeError:
        return "HOOK PLANE: UNARMED (delivery: unknown)"
    failures = []
    if _commit_hook_step_failed(report):
        failures.append("commit hook: MISSING")
    dark = _dark_hook_port(report)
    if dark:
        failures.append(dark)
    extra = "; ".join(failures) or None
    return module.hook_plane_status_line(report.hook_plane, extra_failure=extra)


#: `run_step` name of the git-hook install step. The session-hook probe above
#: cannot see a missing prepare-commit-msg hook, so without this the first line
#: read ARMED on a box whose commits carried no routing trailers (F17).
HOOKS_FLEET_STEP = "install git hooks fleet"


def _commit_hook_step_failed(report: Report) -> bool:
    return any(step.name == HOOKS_FLEET_STEP and not step.ok for step in report.steps)


def _verdict_body(report: Report) -> str:
    """Render the session-facing verdict. Never None: the hook-plane status
    line (`_hook_plane_status_line`) is written on EVERY run, healthy or not,
    so a session never has to infer health from the surface's absence.

    Terse by contract: a session reads this as context on every turn, so it
    carries the fact and the one move that follows from it, never the reasoning
    that produced it. The JSON report holds the detail.
    """
    sections: list[str] = []

    failed = [step for step in report.steps if not step.ok]
    if failed:
        # "".splitlines() is [], so an
        # empty detail (StepResult.detail's own default) raised IndexError here,
        # which _record_session_surfaces_best_effort then swallowed, losing the
        # whole verdict surface for a `list index out of range` line instead of
        # the actual failures.
        lines = [
            f"- `{step.name}`: {((step.detail or '').strip().splitlines() or [''])[0][:200]}"
            for step in failed
        ]
        sections.append(
            "## Pre-boot steps that failed\n\n"
            + "\n".join(lines)
            + "\n\nThe setup script exits 0 whatever its verdicts, so this did not stop the "
            "container from starting. Treat the affected surface as absent, not working."
        )

    if _commit_hook_step_failed(report):
        vehicle = "coordinator/bin/coordinator-ensure-prepare-commit-msg-hook.py"
        sections.append(
            "## Commit hook missing — commits are unattributed\n\n"
            "prepare-commit-msg is not installed, so commits carry no Session-Id/Operator "
            "trailers: write-claim tracking misses executor writes and a git-commit-agent "
            "phase halts COMMIT-PARTIAL on orphans. Before committing, run "
            f"`python3 <engine-root>/{vehicle}` from each repo you will commit in, then "
            "confirm `.git/hooks/prepare-commit-msg` exists."
        )

    if report.global_doctrine is not None and report.global_doctrine.get("source") is None:
        sections.append(
            "## No global doctrine\n\n"
            "No doctrine source was found at pre-boot. This session runs doctrine-blind: "
            "absent standing rules are absent, not satisfied."
        )

    install_paths = report.plugin_install_path or {}
    if install_paths and not install_paths.get("resolves"):
        if install_paths.get("read_error"):
            detail = f"the record could not be read: {install_paths['read_error']}"
        else:
            named = ", ".join(
                f"`{entry['key']}` -> `{entry['install_path']}` "
                f"({entry.get('reason', 'unresolvable')})"
                for entry in install_paths.get("entries", [])
                if not (entry.get("path_exists") and entry.get("manifest_readable"))
            ) or "no plugin is recorded as installed at all"
            detail = f"registered but not resolvable: {named}"
        sections.append(
            "## A plugin's install path does not resolve\n\n"
            f"`{install_paths.get('record_path')}` — {detail}.\n\n"
            "`${CLAUDE_PLUGIN_ROOT}` expands to EMPTY for that plugin, so every hook it "
            "registers fails open and produces no output. Hooks cannot report this: treat "
            "the whole hook plane as absent, not working, and do not read a silent hook as "
            "a passing one."
        )

    hook_plane = report.hook_plane or {}
    if hook_plane and not (hook_plane.get("hooks_registered") and hook_plane.get("content_root_resolves")):
        broken = []
        if not hook_plane.get("hooks_registered"):
            broken.append(
                f"`hooks` in `{hook_plane.get('settings_path')}` is empty and the coordinator "
                f"plugin delivers none ({(hook_plane.get('plugin_hooks') or {}).get('reason')}) — "
                "no coordinator hook is registered, so every autofire hook produces nothing"
            )
        if not hook_plane.get("content_root_resolves"):
            broken.append(
                "the content root resolves through no rung — every no-launcher fence in a "
                "ceremony exits 1"
            )
        sections.append(
            "## The hook plane is NOT armed\n\n"
            + "\n".join(f"- {line}" for line in broken)
            + "\n\nA hook that produces no output is indistinguishable from one that "
            "passed, so do not read silence as success: a ceremony started here runs "
            "with no engine-minted run-id and no claimed-baton list, and reports success "
            "anyway. Check for `additionalContext` rather than assuming it. Remedy: "
            "re-run the install orchestrator "
            "(`python3 <engine clone>/coordinator_core/install/maximalist.py --non-interactive`) "
            "and read the step above it in the report for why it stopped."
        )

    unresolved = (report.session_path or {}).get("unresolved") or []
    if unresolved:
        missing = ", ".join(f"`{name}`" for name in unresolved)
        sections.append(
            "## Missing binaries on the image\n\n"
            f"Not resolvable at pre-boot: {missing}. Anything depending on them is inert; "
            "`python3` in that list means the coordinator hook plane cannot run at all."
        )

    status_line = _hook_plane_status_line(report)
    if not sections:
        return (
            f"{status_line}\n\n"
            "# Cloud pre-boot verdict\n\n"
            "Written by `cloud_setup.py` before this session started; every other pre-boot "
            "check passed. Full detail: "
            f"`{INSTALL_REPORT_PATH}`.\n"
        )
    return (
        f"{status_line}\n\n"
        "# Cloud pre-boot verdict\n\n"
        "Written by `cloud_setup.py` before this session started. Full detail: "
        f"`{INSTALL_REPORT_PATH}`.\n\n" + "\n\n".join(sections) + "\n"
    )


def _readiness_section(script: Path | None) -> str:
    """The readiness instruction, naming the worker only at a path that exists."""
    if script is None:
        return (
            "## Retrieval readiness\n\n"
            f"The readiness worker (`{WORK_TARGET_SCRIPT}`) is not in this container, so readiness "
            "is unknown: say so before relying on retrieval, and never fall back to grep silently.\n\n"
        )
    return (
        "## Retrieval readiness\n\n"
        f"At session start run `python3 {script.as_posix()} --status` (exit 0 = ready). A SessionStart hook "
        "has already tried to download every published index. Verdict `not_ready`: run the same script with no "
        "arguments before any code question; it tries again, in about a minute. Never fall back to grep "
        "without saying so.\n\n"
    )


UE_READINESS_HEADING = "## UE retrieval readiness\n\n"


def ue_readiness_text(
    because: "list[str]", script: Path | None, not_served: "list[str] | None" = None
) -> str:
    """The UE retrieval readiness instruction, stated the way index readiness
    is; empty when no mounted repo needs Unreal retrieval.

    `not_served` is what the addon's installer recorded for a degraded install
    (exit 20): the tiers the published release does not supply. Listed so a
    session knows which engine tools answer.
    """
    if not because:
        return ""
    reasons = "; ".join(because)
    if script is None:
        return (
            UE_READINESS_HEADING
            + f"Unreal retrieval is needed here ({reasons}), but the readiness worker "
            f"(`{UE_RETRIEVAL_SCRIPT}`) is not in this container, so readiness is unknown: say so "
            "before relying on engine facts, and never answer an Unreal question from memory silently.\n\n"
        )
    degraded = ""
    if not_served:
        degraded = (
            "The install is working and degraded. The published engine release does not supply, "
            "and this box does not serve:\n\n"
            + "".join(f"- {' '.join(str(entry).split())}\n" for entry in not_served)
            + "\nEngine tools backed by those answer a typed not-served verdict; the structural "
            "index and docs band answer.\n\n"
        )
    return (
        UE_READINESS_HEADING
        + f"Unreal retrieval is needed here ({reasons}). At session start run "
        f"`python3 {script.as_posix()} --status` (exit 0 = ready: the engine structural index and "
        "docs band are installed and served; its `not_served` list names what is not). Not ready "
        "and nothing installing: run the same script with `--run` (`--plan` prints what it would "
        "do); never answer an Unreal question from memory without saying so.\n\n"
        + degraded
    )


def _no_retrieval_section(report: Report) -> str:
    """What a session without example-retrieval-repo's checkout is told; empty when the checkout is there."""
    if not retrieval_half_skipped(report):
        return ""
    return (
        "## No code index in this session\n\n"
        f"`{RETRIEVAL_REPO_SLUG}` is not one of this session's repositories, so its tools do not answer here. "
        "Say so once, before you rely on grep for a question about the code. To have it, select "
        f"`{RETRIEVAL_REPO_SLUG}` as a further repository of this environment and start a new session.\n\n"
    )


def _prerequisites_section(report: Report) -> str:
    """What the retrieval installer could not reach at pre-boot, and what the session is
    not served for it; empty when nothing was missing."""
    gaps = (report.retrieval_prerequisites or {}).get("gaps") or []
    if not gaps:
        return ""
    return (
        "## Retrieval prerequisites missing at pre-boot\n\n"
        + "".join(f"- `{gap['what']}` ({gap['reason']}). Not served: {gap['not_served']}.\n" for gap in gaps)
        + "\nTreat what is listed as absent, not slow: say so before relying on it. It needs the "
        "host allowed in this environment's network settings, or GitHub auth supplied, and a new "
        "session.\n\n"
    )


def _ue_readiness_section(report: Report) -> str:
    state = report.ue_retrieval or {}
    return ue_readiness_text(
        state.get("needed_because") or [], ue_retrieval_script(report), state.get("not_served")
    )


def refresh_ue_orientation(
    because: "list[str]", script: Path | None, not_served: "list[str] | None"
) -> bool:
    """Rewrite the UE readiness section of the orientation rule in place, for the
    worker to call once its install has ended. False, changing nothing, when the
    rule or its UE section is absent."""
    path = _claude_home() / "rules" / SESSION_ORIENTATION_RULE
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    start = text.find(UE_READINESS_HEADING)
    if start < 0:
        return False
    following = text.find("\n## ", start + len(UE_READINESS_HEADING))
    end = len(text) if following < 0 else following + 1
    try:
        return _write_rule_surface(
            SESSION_ORIENTATION_RULE,
            text[:start] + ue_readiness_text(because, script, not_served) + text[end:],
        )
    except OSError:
        return False


def _orientation_body(report: Report) -> str | None:
    """Render the container's ordinary shape, or None when there is nothing to state.

    Deliberately NOT a verdict. A cloud container carries several checkouts by
    construction — the coordinator and engine repos have to be present for the
    system to run at all — so a session whose working directory sits above them
    all is the normal case, not a degraded one. What follows from it is that no
    single work target is implied, which is a fact to state plainly and once.
    One mounted repo leaves only what retrieval needs or lacks to state.
    """
    if not report.rag_project_root_ambiguity:
        retrieval = (
            _no_retrieval_section(report) + _ue_readiness_section(report) + _prerequisites_section(report)
        )
        if not retrieval:
            return None
        return (
            "# Cloud session orientation\n\n"
            "Written by `cloud_setup.py` before this session started.\n\n" + retrieval
        )
    mounted = ", ".join(f"`{name}`" for name in sorted(report.rag_project_root_ambiguity))
    keys = [key for key, value in (report.machine_local_keys or {}).items() if "/" in str(value)]
    known = ", ".join(f"`{key}`" for key in sorted(keys)) if keys else "none registered"
    return (
        "# Cloud session orientation\n\n"
        "Written by `cloud_setup.py` before this session started.\n\n"
        "## Several repos are mounted\n\n"
        f"Checkouts mounted: {mounted}. This is the ordinary shape of a cloud container — the "
        "coordinator and engine repos are present because the system needs them to run — and the "
        "session's working directory is above all of them rather than inside one.\n\n"
        "## Which one the work is in\n\n"
        f"`{SESSION_FOCUS_ENV}` declares it. Read it from this session's environment:\n\n"
        f"- **Set** — one `repos.*` key or several, comma-separated. Every listed repo is a work "
        "target; the others are here to hold the system up. The **first** is the repo "
        "example-retrieval-repo answers for when a call names no `repo=`.\n"
        f"- **Unset** — the work target is **unspecified**. That is a normal state, not a "
        "shortfall: every index that exists is intact and queryable, and a call answers as soon "
        "as it names the repo it means.\n\n"
        f"Addressable keys: {known}. Pass one as `repo=\"repos.<key>\"` on a call, or set "
        f"`{SESSION_FOCUS_ENV}` (e.g. `repos.a,repos.b`) for the whole session.\n\n"
        + (_no_retrieval_section(report) or _readiness_section(work_target_script(report)))
        + _ue_readiness_section(report)
        + _prerequisites_section(report)
        + "## Working in the shared tree\n\n"
        "- A mid-turn user interrupt kills every background subagent: commit early and often, "
        "and prefer short-lived agents.\n"
        "- Never `git stash`, `git checkout -p`, or any interactive git: other agents' uncommitted "
        "work shares this tree.\n"
        "- Subagents never commit; the EM commits with explicit pathspecs and pushes.\n"
        "- Before syncing with main (or any branch), commit in-flight work to the session branch: "
        "a merge needs a clean tree and stash/worktree are banned.\n"
        "- Run the fast tier or the tests covering your surface, never the full suite.\n"
    )


def _settings_home() -> Path:
    """The settings home this script installs into: the process env first (set by
    `set_engine_env`), else the derivation `_engine_env` would export."""
    return Path(os.environ.get("COORDINATOR_SETTINGS_HOME") or _engine_env()["COORDINATOR_SETTINGS_HOME"])


def _write_rule_surface(basename: str, body: str | None, root: Path | None = None) -> bool:
    """Land (or clear) one `*.md` surface under `root` (default `<claude_home>/rules`).

    Shared write mechanic for `write_session_orientation` and
    `write_session_verdict`: render → unlink-if-None → mkdir → write. Each
    caller keeps its own renderer and its own report bookkeeping; only the
    mechanics are shared. Returns whether a file was written.
    """
    rule_path = (root if root is not None else _claude_home() / "rules") / basename
    if body is None:
        rule_path.unlink(missing_ok=True)
        return False
    rule_path.parent.mkdir(parents=True, exist_ok=True)
    rule_path.write_text(body, encoding="utf-8", newline="\n")
    return True


def write_session_orientation(report: Report) -> None:
    """Land the container's ordinary shape where a session reads it.

    Kept apart from `write_session_verdict` on purpose: filing "several repos are
    mounted" beside a list of failures teaches a reader to treat the normal cloud
    shape as breakage, which is the opposite of what it means.
    """
    _write_rule_surface(SESSION_ORIENTATION_RULE, _orientation_body(report))


def write_session_verdict(report: Report) -> None:
    """Land the pre-boot verdict as a plain file under the settings home.

    Not under `<claude_home>/rules/`: that directory is loaded into every
    session and this verdict changes no agent behaviour. The doctor boot
    banners read it from the settings home instead.

    Written on EVERY run, healthy or not (claude-klabauter#26 (3)): its first
    line always states the hook-plane status plainly (ARMED/UNARMED plus the
    delivery surface), so a session can read that off the file's presence AND
    its content, and silence never stands for health. A clean run's body still
    differs from a broken one's — no `##` failure sections follow the status
    line — but the file itself is never absent.
    """
    verdict_dir = _settings_home()
    rule_path = verdict_dir / SESSION_VERDICT_RULE
    written = _write_rule_surface(SESSION_VERDICT_RULE, _verdict_body(report), verdict_dir)
    report.session_verdict = {"written": written, "path": str(rule_path) if written else None}


def write_report(report: Report) -> None:
    INSTALL_REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    INSTALL_REPORT_PATH.write_text(json.dumps(report.to_dict(), indent=2), newline="\n")


def _safe_print(text: str) -> None:
    """Print text that may contain content this process did not choose, without
    ever raising past this call.

    Called from `_print_summary`, which runs in `main` outside any `run_step`
    net. `step.detail` is built from raw subprocess stderr / exception text
    (git, pip, the install orchestrator), so a minimal-locale host (LANG=C, no
    UTF-8) can hand this a non-ASCII byte `print()` cannot encode. An
    encoding-safe write makes that failure impossible rather than caught: a
    try/except around the call would still lose the whole summary (and the
    install report, written after it) the moment one byte is odd, where
    sanitizing keeps the summary visible.
    """
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    safe_text = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
    print(safe_text)


def _print_summary(report: Report) -> None:
    """Print every step's verdict AND its elapsed time, plus the phase total.

    The elapsed figures are printed, not merely stored, because the setup log is
    the artifact a later verification reads the pre-boot budget out of: the JSON
    report can be lost with the container, while the log is what the operator
    already has in front of them.
    """
    _safe_print("[cloud_setup] summary:")
    total = 0.0
    for step in report.steps:
        verdict = "OK" if step.ok else "FAILED"
        elapsed = f"{step.elapsed_s:.2f}s" if step.elapsed_s is not None else "unmeasured"
        total += step.elapsed_s or 0.0
        _safe_print(f"  - {step.name}: {verdict} [{elapsed}] ({step.detail})")
    report.total_elapsed_s = total
    _safe_print(f"[cloud_setup] pre-boot elapsed total: {total:.2f}s across {len(report.steps)} steps")
    # The corpus non-action still reaches the log, without buying a pipeline step
    # for a literal — Review: coordinator:overengineering-reviewer (F7).
    _safe_print(
        "[cloud_setup] engine vector store: NOT hydrated, by design (lazy tier). "
        "Structural and lexical retrieval work now; semantic retrieval reports a typed "
        "not-hydrated verdict rather than an empty result list."
    )
    ue = report.ue_retrieval or {}
    if ue.get("pid"):
        _safe_print(
            f"[cloud_setup] UE retrieval (structural index + docs band): installing in the background, "
            f"pid {ue['pid']}; status file {ue['status_file']}."
        )
    elif ue.get("needed_because"):
        _safe_print(f"[cloud_setup] UE retrieval: needed, NOT started: {ue.get('blocked') or ue.get('error')}.")
    if report.auto_compact:
        _safe_print(
            "[cloud_setup] auto-compact window pinned: "
            f"{report.auto_compact['window_tokens']} tokens "
            f"(env {report.auto_compact['env_var']}="
            f"{report.auto_compact['env_rung_on_disk']!r}, settings "
            f"{report.auto_compact['settings_key']}="
            f"{report.auto_compact['settings_rung_on_disk']!r}). "
            "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE lowers the cut within it; at 80 that is ~0.8x."
        )
    # The env-var box is filled by hand before any session exists, so the value it
    # needs is printed where the operator filling it is already looking.
    if report.session_path:
        _safe_print(
            "[cloud_setup] cloud env-var box needs, verbatim and unquoted:\n"
            f"  PATH={report.session_path['env_box_value']}"
        )
        if report.session_path["unresolved"]:
            _safe_print(
                f"[cloud_setup] NOT resolvable on this image: {report.session_path['unresolved']}"
            )


def _dir_size_bytes(path: Path) -> int:
    """Recursive directory size via `os.scandir`, one call per level — never a
    `du` subprocess, and never `Path.rglob`'s slower stat-per-match walk."""
    total = 0
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        total += _dir_size_bytes(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except OSError:
        return total
    return total


def reap_stale_pytest_trees(report: Report) -> None:
    """Remove `pytest-of-*` trees under the system temp dir whose own mtime is
    older than `STALE_PYTEST_TREE_AGE_S`, and report the bytes freed.

    claude-klabauter#27: pytest's own retention keeps the last 3 base
    directories per caller, unbounded in practice across many concurrent test
    waves — trees observed up to ~21G each. Once the container volume fills,
    every Bash/Write/Edit call fails ENOSPC, including the harness's own
    subprocess-output capture, so in-flight executor work is lost with no
    diagnosable error at the point of loss.

    Bounded and cheap by construction: no subprocess (spawning `du`/`find`
    would itself add the cost this reaper exists to cut), one `os.scandir`
    per directory level (`_dir_size_bytes`, this function's own top-level
    scan), and a strict age floor. A tree younger than the floor may still be
    owned by a concurrent run — its mtime keeps advancing while it writes —
    so it is left alone and recorded as skipped, never removed on a guess.

    Never raises: an unreadable temp root, or one tree's `rmtree` failing, is
    a recorded verdict, not a broken pipeline step.
    """
    tmp_root = Path(tempfile.gettempdir())
    removed: list[str] = []
    skipped: list[str] = []
    freed_bytes = 0
    now = time.time()
    try:
        entries = list(os.scandir(tmp_root))
    except OSError as e:
        report.pytest_tree_reap = {
            "tmp_root": str(tmp_root),
            "removed": removed,
            "skipped": skipped,
            "bytes_freed": 0,
            "error": f"{type(e).__name__}: {e}",
        }
        return

    for entry in entries:
        if not entry.name.startswith(STALE_PYTEST_TREE_PREFIX):
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            age_s = now - entry.stat(follow_symlinks=False).st_mtime
        except OSError as e:
            skipped.append(f"{entry.name} (stat failed: {type(e).__name__}: {e})")
            continue
        if age_s < STALE_PYTEST_TREE_AGE_S:
            skipped.append(f"{entry.name} (age {int(age_s)}s < floor {STALE_PYTEST_TREE_AGE_S}s)")
            continue
        size = _dir_size_bytes(Path(entry.path))
        try:
            shutil.rmtree(entry.path)
        except OSError as e:
            skipped.append(f"{entry.name} (rmtree failed: {type(e).__name__}: {e})")
            continue
        removed.append(entry.name)
        freed_bytes += size

    report.pytest_tree_reap = {
        "tmp_root": str(tmp_root),
        "removed": removed,
        "skipped": skipped,
        "bytes_freed": freed_bytes,
    }
    _safe_print(
        f"[cloud_setup] pytest tree reaper: removed {len(removed)}, "
        f"freed {freed_bytes} byte(s), skipped {len(skipped)}"
    )


def _uv_cache_dir() -> Path:
    """uv's cache root by its own precedence: `UV_CACHE_DIR`, then
    `$XDG_CACHE_HOME/uv`, then `~/.cache/uv` — resolved in-process, not by a
    `uv cache dir` spawn."""
    explicit = os.environ.get("UV_CACHE_DIR")
    if explicit:
        return Path(explicit)
    xdg = os.environ.get("XDG_CACHE_HOME")
    return (Path(xdg) if xdg else Path.home() / ".cache") / "uv"


def reclaim_uv_cache(report: Report) -> None:
    """Clear the uv cache the retrieval install leaves behind, and report the bytes.

    The retrieval install's uv resolve leaves several GB in the cache (7.2 GB
    observed, example-retrieval-repo-ue-addon#48 B3) that nothing in a session reuses, on a
    volume the lazy engine-corpus extraction later needs: left in place it
    turned that extraction into ENOSPC. The installed environment does not
    depend on the cache, so clearing it costs only a re-download if a later
    install resolves again.

    Through `uv cache clean`, not an rmtree: uv holds a lock on its cache and
    owns its layout. Never raises — no uv, no cache, or a failed clean is a
    recorded verdict, not a broken pipeline step.
    """
    cache_dir = _uv_cache_dir()
    verdict: dict = {"cache_dir": str(cache_dir)}
    report.uv_cache_reclaim = verdict
    # Keyed on the install having run, not on the cache existing: a cache this
    # run did not fill is an operator's, and is not this step's to clear.
    if report.rag_install is None:
        verdict["skipped"] = "retrieval install did not run"
        return
    if report.rag_install.get("deferred"):
        verdict["skipped"] = "retrieval install still running in the background"
        return
    if not cache_dir.is_dir():
        verdict["skipped"] = "no uv cache on disk"
        return
    uv = shutil.which("uv")
    if uv is None:
        verdict["skipped"] = "uv not on PATH"
        return
    verdict["bytes_before"] = _dir_size_bytes(cache_dir)
    try:
        with interpreter_install_lock() as free:
            if not free:
                verdict["skipped"] = "a background worker is installing into the retrieval interpreter"
                return
            result = subprocess.run(
                [uv, "cache", "clean"],
                capture_output=True,
                text=True,
                timeout=UV_CACHE_CLEAN_TIMEOUT_S,
                # stdin explicitly closed, not inherited; see _git_clone's comment.
                stdin=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    except (OSError, subprocess.TimeoutExpired) as e:
        verdict["error"] = f"{type(e).__name__}: {e}"
        return
    if result.returncode != 0:
        verdict["error"] = f"exit {result.returncode}: {result.stderr.strip()}"
    verdict["bytes_after"] = _dir_size_bytes(cache_dir)
    _safe_print(
        "[cloud_setup] uv cache reclaim: freed "
        f"{verdict['bytes_before'] - verdict['bytes_after']} byte(s)"
    )


def _absolute_python3() -> str:
    """An absolute `python3` resolved off the image, else this interpreter."""
    search = _image_search_path(_image_default_path().split(":"))
    found = shutil.which("python3", path=search)
    if found and os.path.isabs(found):
        return found
    return sys.executable


def _rewrite_bare_python3(hooks: object, interpreter: str) -> int:
    """Point every hook whose `command` is bare `python3` at `interpreter`.

    Returns the number rewritten. Walks the `{event: [{hooks: [{command}]}]}`
    shape shared by `hooks.json` and `settings.json`.
    """
    changed = 0
    if not isinstance(hooks, dict):
        return 0
    for groups in hooks.values():
        for group in groups if isinstance(groups, list) else []:
            for hook in group.get("hooks", []) if isinstance(group, dict) else []:
                if isinstance(hook, dict) and hook.get("command") == "python3":
                    hook["command"] = interpreter
                    changed += 1
    return changed


def _atomic_write_json(path: Path, data: dict) -> None:
    """pid-unique tmp sibling: concurrent writers of one settings.json never share a tmp."""
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8", newline="\n")
        tmp_path.replace(path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def pin_hook_interpreter(report: Report) -> None:
    """Register hook commands by absolute interpreter, resolved here.

    A registered `python3` is looked up on the session's PATH; a PATH that
    resolves nothing then silences the very hook plane that would report it.
    Rewrites bare `python3` commands in the coordinator clone's `hooks.json`
    and in `settings.json`, in place, idempotently.
    """
    interpreter = _absolute_python3()
    verdict: dict = {"interpreter": interpreter, "rewritten": {}}
    report.hook_interpreter = verdict
    targets = [
        Path(CLONES["coordinator-claude"]["dest"]).joinpath(*_hook_plane_module().PLUGIN_HOOKS_REL),
        _claude_home() / "settings.json",
    ]
    for path in targets:
        if not path.is_file():
            verdict["rewritten"][str(path)] = "absent"
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        hooks = data.get("hooks")
        count = _rewrite_bare_python3(hooks, interpreter)
        if count:
            _atomic_write_json(path, data)
        verdict["rewritten"][str(path)] = count


def _add_session_start_hook(marker: str, hook: dict, matcher: str | None = None) -> bool:
    """Merge one SessionStart hook into `settings.json`; False when `marker` already names one."""
    settings_path = _claude_home() / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8")) if settings_path.is_file() else {}
    groups = settings.setdefault("hooks", {}).setdefault("SessionStart", [])
    if any(
        marker in str(h.get("command", ""))
        for g in groups
        if isinstance(g, dict)
        for h in g.get("hooks", [])
        if isinstance(h, dict)
    ):
        return False
    groups.append({**({"matcher": matcher} if matcher else {}), "hooks": [hook]})
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(settings_path, settings)
    return True


#: Above the worker's own SESSION_START_LIMIT_S, so the worker ends itself and records why.
INDEX_HOOK_TIMEOUT_S = 120


def register_index_hook(report: Report) -> None:
    """Have the session land, before its first turn, every published index setup could not.

    external-constraint: a setup script has no GitHub credentials; a running session has.
    """
    script = None if retrieval_half_skipped(report) else work_target_script(report)
    if script is None:
        report.index_hook = {"skipped": "no retrieval half, or no worker on disk"}
        return
    command = f"{shlex.quote(_absolute_python3())} {shlex.quote(str(script))} --session-start"
    added = _add_session_start_hook(
        WORK_TARGET_SCRIPT,
        {"type": "command", "command": command, "timeout": INDEX_HOOK_TIMEOUT_S},
        matcher="startup|resume",
    )
    report.index_hook = {"command": command, "already_registered": not added}


def register_path_probe_hook(report: Report) -> None:
    """Add the SessionStart PATH-placeholder probe to `settings.json` hooks.

    Merge, never clobber; a probe already registered is left alone. The
    command carries an absolute interpreter so it runs on a broken PATH.
    """
    probe = ENGINE_CURRENT_LINK.joinpath(*PATH_PROBE_REL)
    command = f"{shlex.quote(_absolute_python3())} {shlex.quote(str(probe))}"
    added = _add_session_start_hook(PATH_PROBE_REL[-1], {"type": "command", "command": command, "timeout": 10})
    report.path_probe = {"command": command, "already_registered": not added}


STOP_HOOK_SCRIPT = "stop-hook-git-check.sh"
_STOP_ONCE_BEGIN = "# >>> coordinator: stop hook blocks once per session >>>"
_STOP_ONCE_END = "# <<< coordinator: stop hook blocks once per session <<<"
_STOP_ONCE_BLOCK = (
    _STOP_ONCE_BEGIN
    + "\n"
    + """# Cloud only. The marker is touched only when this hook exits 2, so a clean
# stop never spends it; once spent, every later stop in the session passes.
# Quiet while a sentinel is armed or once the upstream branch is gone.
if [[ "${CLAUDE_CODE_REMOTE:-}" = "true" ]]; then
  coordinator_stop_sid=$(echo "$input" | jq -r '.session_id // empty')
  if [[ -n "$coordinator_stop_sid" ]]; then
    coordinator_stop_marker="/tmp/coordinator-stop-hook-blocked-${coordinator_stop_sid//[^A-Za-z0-9_-]/_}"
    if [[ -e "$coordinator_stop_marker" ]]; then
      exit 0
    fi
    # An armed autonomous/mise sentinel owns the commit cadence; a deleted
    # upstream branch must not be recreated by obeying "push".
    if [[ -e "${TMPDIR:-/tmp}/coordinator/_fleet/autonomous-run-${coordinator_stop_sid}" || -e "${TMPDIR:-/tmp}/autonomous-run-${coordinator_stop_sid}" ]]; then
      exit 0
    fi
    coordinator_stop_ref=$(git symbolic-ref -q HEAD 2>/dev/null)
    if [[ -n "$coordinator_stop_ref" && "$(git for-each-ref --format='%(upstream:track)' "$coordinator_stop_ref" 2>/dev/null)" = "[gone]" ]]; then
      exit 0
    fi
    trap 'coordinator_stop_rc=$?; if [[ $coordinator_stop_rc -eq 2 ]]; then touch "$coordinator_stop_marker"; fi; exit $coordinator_stop_rc' EXIT
  fi
fi
"""
    + _STOP_ONCE_END
    + "\n"
)
_STOP_RECURSION_CHECK = re.compile(
    r'^if \[\[ "\$stop_hook_active" = "true" \]\]; then\n[ \t]*exit 0\n[ \t]*fi\n', re.M
)
_STOP_ONCE_SPAN = re.compile(re.escape(_STOP_ONCE_BEGIN) + r".*?" + re.escape(_STOP_ONCE_END) + r"\n", re.S)


def cap_stop_hook_once_per_session(report: Report) -> None:
    """Make the platform stop git-check hook block at most once per cloud session.

    The platform lays `~/.claude/stop-hook-git-check.sh` and may re-lay it, so
    this re-applies every boot: an existing block is replaced in place, a
    missing one goes immediately after the hook's recursion check. A script
    with no recognisable recursion check raises -- the platform changed the
    file, and a silent skip would leave the per-turn noise unexplained.
    """
    script = _claude_home() / STOP_HOOK_SCRIPT
    verdict: dict = {"script": str(script)}
    report.stop_hook_once = verdict
    if not script.is_file():
        verdict["skipped"] = "platform stop hook not present"
        return
    text = script.read_text(encoding="utf-8")
    if _STOP_ONCE_SPAN.search(text):
        patched = _STOP_ONCE_SPAN.sub(lambda _m: _STOP_ONCE_BLOCK, text, count=1)
        verdict["action"] = "replaced"
    else:
        anchor = _STOP_RECURSION_CHECK.search(text)
        if anchor is None:
            raise RuntimeError(f"{script}: recursion check not found; once-per-session block not applied")
        patched = text[: anchor.end()] + "\n" + _STOP_ONCE_BLOCK + text[anchor.end():]
        verdict["action"] = "inserted"
    if patched == text:
        verdict["action"] = "unchanged"
        return
    mode = script.stat().st_mode
    tmp_path = script.with_suffix(script.suffix + ".tmp")
    tmp_path.write_text(patched, encoding="utf-8", newline="\n")
    os.chmod(tmp_path, mode)
    tmp_path.replace(script)


def follow_engine_link_in_pth(report: Report) -> None:
    """Make the interpreter's `coordinator_core` path follow `ENGINE_CURRENT_LINK`.

    A plain-path `.pth` naming the frozen clone binds `coordinator_core` to that
    tree in every interpreter, so once the SessionStart repin points the link at
    a fresher checkout the dispatch root and the bound engine diverge and the
    guard plane cannot evaluate. Rewrites only a `.pth` whose whole content is
    the frozen clone path; anything else is left alone.
    """
    frozen = str(Path(CLONES["klabauter"]["dest"]))
    verdict: dict = {"link": str(ENGINE_CURRENT_LINK), "rewritten": [], "left": []}
    report.engine_pth = verdict
    if not (ENGINE_CURRENT_LINK.is_symlink() and ENGINE_CURRENT_LINK.exists()):
        verdict["skipped"] = "engine link is not a live symlink"
        return
    dirs: list[str] = []
    try:
        import site

        dirs += site.getsitepackages() + [site.getusersitepackages()]
    except Exception:  # noqa: BLE001 - a site probe failure is a recorded empty scan
        pass
    dirs.append(sysconfig.get_path("purelib"))
    for directory in dict.fromkeys(dirs):
        for pth in sorted(Path(directory).glob("__editable__.coordinator_core-*.pth")):
            try:
                if pth.read_text(encoding="utf-8").strip() == frozen:
                    pth.write_text(str(ENGINE_CURRENT_LINK) + "\n", encoding="utf-8", newline="\n")
                    verdict["rewritten"].append(str(pth))
                else:
                    verdict["left"].append(str(pth))
            except OSError as e:
                verdict["left"].append(f"{pth}: {e}")


def _record_session_surfaces_best_effort(report: Report) -> None:
    """Resolve the env-box PATH and land the verdict surface, swallowing failures.

    Both are post-pipeline and therefore outside `run_step`'s net, and neither
    may break the exit-zero contract the cloud setup script is held to. They are
    attempted independently: a failure to resolve PATH must not also cost the
    session its verdict.
    """
    try:
        resolve_session_path(report)
    except Exception as e:  # noqa: BLE001 - a determination must not break exit-zero
        _safe_print(f"[cloud_setup] could not resolve the session PATH value: {e}")
    try:
        write_session_verdict(report)
    except Exception as e:  # noqa: BLE001 - nor may the surface that reports it
        _safe_print(f"[cloud_setup] could not write the session verdict surface: {e}")
    try:
        write_session_orientation(report)
    except Exception as e:  # noqa: BLE001 - nor the one that states the normal shape
        _safe_print(f"[cloud_setup] could not write the session orientation surface: {e}")


def _write_report_best_effort(report: Report) -> None:
    """Write the install report, swallowing any failure.

    Both exits from `main` -- precondition refusal and normal completion --
    route through here. Neither may let a report-write failure break the
    exit-zero contract the cloud setup script is held to.
    """
    try:
        write_report(report)
    except Exception as e:  # noqa: BLE001 - even the report write must not raise
        print(f"[cloud_setup] could not write install report: {e}")


#: Test runner deps the repos' test commands need — mirrors agent-klabauter's
#: `[project.optional-dependencies] test` (parity pinned by test_cloud_setup_test_deps.py).
TEST_DEPS = ("pytest>=9.1", "pytest-xdist>=3.8", "pytest-timeout>=2.3", "bcrypt>=3.1.5")
_TEST_DEP_MODULES = "import pytest, xdist, pytest_timeout, bcrypt"


def install_test_deps(report: Report) -> None:
    """pip-install `TEST_DEPS` into each session interpreter (`python`, `python3`, this
    one) that cannot already import them. Raises naming every interpreter that failed."""
    interpreters: list[str] = []
    for cand in (shutil.which("python"), shutil.which("python3"), sys.executable):
        if cand and os.path.realpath(cand) not in {os.path.realpath(i) for i in interpreters}:
            interpreters.append(cand)
    # The image's system interpreter is PEP 668-marked; this disposable container is the
    # environment, so the marker guards nothing here.
    env = {**os.environ, "PIP_BREAK_SYSTEM_PACKAGES": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
    kw = dict(capture_output=True, text=True, stdin=subprocess.DEVNULL,
              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    failed: list[str] = []
    for py in interpreters:
        if subprocess.run([py, "-c", _TEST_DEP_MODULES], timeout=30, **kw).returncode == 0:  # popup-intentional-last-resort: Linux-only cloud bootstrap, importable before coordinator_core
            continue
        result = subprocess.run([py, "-m", "pip", "install", "--quiet", *TEST_DEPS], timeout=300, env=env, **kw)  # popup-intentional-last-resort: Linux-only cloud bootstrap, importable before coordinator_core
        if result.returncode != 0:
            failed.append(f"{py}: {(result.stderr or result.stdout).strip()[-300:]}")
    if failed:
        raise RuntimeError("test deps install failed — " + "; ".join(failed))


def main(argv: "list[str] | None" = None) -> int:
    # Takes no arguments. Any argument, `--help` included, must not fall through to
    # a full provisioning run: that mutates hooks, settings and installs on a
    # live session whose operator only asked what the script does.
    args = argv or []
    if args:
        print(__doc__ if args[0] in ("-h", "--help") else
              f"[cloud_setup] takes no arguments; refusing {args!r} (see --help)")
        return 0 if args[0] in ("-h", "--help") else 2
    ok, reason = host_precondition_met()
    if not ok:
        print(f"[cloud_setup] refusing: {reason}")
        report = Report()
        report.steps.append(StepResult("host precondition", False, reason))
        # The refusal is the single most
        # severe pre-boot outcome, and by write_session_verdict's own rationale
        # is exactly when a session most needs cloud-preboot-verdict.md: the
        # JSON report requires a reader, the rules surface does not.
        _record_session_surfaces_best_effort(report)
        _write_report_best_effort(report)
        return 0
    print(f"[cloud_setup] {reason}")

    report = Report()
    report.checkpoint = True

    # FIRST, cheap disk hygiene ahead of every clone/install step below: a
    # volume already filled by a prior wave's leaked pytest trees fails those
    # steps with ENOSPC before this reaper ever gets a turn.
    run_step("reap stale pytest trees", lambda: reap_stale_pytest_trees(report), report)
    # Cheap, dependency-free (no clone required), so it runs early and
    # survives every later step's failure — see `session_tools_inventory`.
    run_step("session tools inventory", lambda: session_tools_inventory(report), report)
    run_step("clone coordinator-claude", lambda: clone_repo("coordinator-claude"), report)
    run_step("clone klabauter", lambda: clone_repo("klabauter"), report)
    run_step("verify review payload", verify_review_payload, report)
    run_step("set engine env", lambda: set_engine_env(report), report)
    run_step("sweep engine CLI shims", lambda: sweep_engine_cli_shims(report), report)
    run_step("link machine-local CLI onto image PATH", lambda: link_machine_local_cli(report), report)
    # BEFORE scripts/setup.py, not after: setup.py's own install-health phase
    # trust-checks the plugin root this script hands it against these exact
    # registry keys, and refuses fail-loud when they resolve empty. See
    # seed_trust_anchor_keys' docstring for the cascade that ordering caused.
    run_step("seed trust anchor keys", lambda: seed_trust_anchor_keys(report), report)
    run_step("run scripts/setup.py", lambda: run_agent_klabauter_setup(report), report)
    # AFTER setup.py: it writes the launchers this links.
    run_step(
        "link engine CLI shims onto image PATH",
        lambda: link_engine_cli_shims_onto_image_path(report),
        report,
    )
    run_step("register plugin settings", register_plugin_settings, report)
    run_step("apply settings-manifest env", lambda: apply_settings_manifest_env(report), report)
    run_step("verify plugin settings", lambda: verify_plugin_settings(report), report)
    run_step("register live plugin record", register_live_plugin_record, report)
    # Early pin: image-default dirs already resolve `python3`/`git`, so a run
    # killed during the long retrieval install still leaves a usable PATH. The
    # late pin below re-derives it once the language-server dir exists.
    run_step("pin session PATH (early)", lambda: pin_session_path(report), report)
    run_step("pin hook interpreter", lambda: pin_hook_interpreter(report), report)
    run_step("register PATH probe hook", lambda: register_path_probe_hook(report), report)
    run_step("cap stop hook once per session", lambda: cap_stop_hook_once_per_session(report), report)
    run_step("engine .pth follows link", lambda: follow_engine_link_in_pth(report), report)
    run_step("install global doctrine", lambda: install_global_doctrine(report), report)
    run_step("verify global doctrine", lambda: verify_global_doctrine(report), report)

    # The example-retrieval-repo half, AFTER the coordinator trampoline and scripts/setup.py
    # above. That ordering is a hard constraint, not a preference: example-retrieval-repo's
    # installer seeds a concern into the machine-local registry those two steps
    # create, so running it earlier reproduces the documented refusal — and the
    # refusal reads as a example-retrieval-repo defect rather than an ordering one.
    # The registration goes first and unconditionally: it is the half a session
    # cannot repair, and it needs nothing from the checkout.
    run_step("register retrieval MCP entry", lambda: register_retrieval_mcp_entry(report), report)
    run_step(
        f"locate or clone {RETRIEVAL_REPO_SLUG}",
        lambda: locate_or_clone_repo(RETRIEVAL_REPO_SLUG, report),
        report,
    )
    run_step(
        f"locate or clone {RETRIEVAL_UE_ADDON_SLUG}",
        lambda: locate_or_clone_repo(RETRIEVAL_UE_ADDON_SLUG, report),
        report,
    )
    run_step("register machine-local repo keys", lambda: register_machine_local_repo_keys(report), report)
    run_step("register scratch roots", lambda: register_scratch_roots(report), report)
    # AFTER repo-key registration, not before: the fleet installer enumerates
    # registered `repos.*` keys, so running it earlier heals nothing.
    run_step("install git hooks fleet", lambda: install_hooks_fleet(report), report)
    run_step("install test deps", lambda: install_test_deps(report), report)
    run_step("start http hook forwarder", lambda: start_hook_forwarder(report), report)
    run_step(
        "register publish mirror keys",
        lambda: register_publish_mirror_keys(report),
        report,
    )
    # BEFORE the install: a closed host or absent GitHub auth is named here, with
    # what the session will not be served, not found as a failed download inside it.
    run_step("check retrieval prerequisites", lambda: check_retrieval_prerequisites(report), report)
    run_step(f"{RETRIEVAL_REPO_SLUG} cloud install", lambda: run_example_retrieval_repo_cloud_install(report), report)
    # AFTER the retrieval install: a declared step may use the daemon/registry it lands.
    run_step("run declared cloud preboots", lambda: run_declared_cloud_preboots(report), report)
    # BEFORE anything that can start the daemon (in particular the connect-
    # helper step below): this process is the one leg with proxy/token access,
    # and the daemon blocks the very landing it needs once it holds the store.
    # See `land_example_retrieval_repo_repo_bundle`'s docstring; order pinned by
    # scripts/tests/test_cloud_setup_step_order.py.
    run_step(
        "land example-retrieval-repo repo bundle",
        lambda: land_example_retrieval_repo_repo_bundle(report),
        report,
    )
    # AFTER the bundle pull: both take a shallow clone's `shallow.lock`, and this one holds it
    # for minutes on a large history.
    run_step("deepen shallow checkouts", lambda: deepen_shallow_checkouts(report), report)
    # invariant: BEFORE both background workers start, since they install through the cache.
    run_step("reclaim uv cache", lambda: reclaim_uv_cache(report), report)
    # AFTER the bundle pull: it reads the focus key that step writes.
    run_step(
        "start work-target indexing",
        lambda: start_work_target_indexing(report),
        report,
    )
    run_step("register index session-start hook", lambda: register_index_hook(report), report)
    run_step("start UE retrieval install", lambda: start_ue_retrieval_install(report), report)
    run_step("arm retrieval connect helper", lambda: arm_retrieval_connect_helper(report), report)
    run_step("verify MCP registration", lambda: verify_mcp_registration(report), report)
    # AFTER the retrieval install, not beside the other settings writes: that
    # install is what lands the language servers, and a directory enters the
    # pin only when a session binary resolves into it. Pinned earlier, the
    # toolchain dir they share with `claude` was left out of the session PATH
    # while the report's later re-derivation showed it present.
    run_step("pin session PATH", lambda: pin_session_path(report), report)
    # LAST of the pipeline, deliberately: the retrieval installer and
    # scripts/setup.py both touch plugin registration, so a check placed
    # beside the write above would attest to a record a later step could still
    # have replaced with an unresolvable one.
    run_step("verify plugin install paths", lambda: verify_plugin_install_path(report), report)
    # AFTER every writer, because it attests to the composed result rather than
    # to any one step's return. It is the only step that can tell a container
    # that wired nothing from one that wired everything.
    run_step(
        "drop double-fired settings hooks",
        lambda: drop_double_fired_settings_hooks(report),
        report,
    )
    run_step(
        "record warm engine verdict",
        lambda: (record_warm_engine_verdict(report), fail_on_warm_engine_problems(report)),
        report,
    )
    run_step("re-probe hook port", lambda: reprobe_hook_transport(report), report)
    run_step("assert hook plane armed", lambda: assert_hook_plane_armed(report), report)

    _record_session_surfaces_best_effort(report)

    _print_summary(report)

    _write_report_best_effort(report)

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
