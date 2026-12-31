"""coordinator_core.ops.engine_ask_submit -- JSON-RPC "engine_ask.submit": the engine-ask door for a
caller with no Workflow tool (Codex).

Wire params: `ask` xor `sizing`; `ask_source` ("pm" | "relayed", defaults to "relayed" for asks).
The authenticated EM session supplies the session and provider. An explicit `session_id` must
match the authenticated session. `caller` defaults to `<family>-em`, and absolute `cwd` defaults
to the op's repo root. Unresolved identity returns `bad-request` with `routing_status: routing-unresolved`. Optional
`repo`, `agent_id`, `notify_to`, the hook's optional args (`em_context`, `context`, `brief`, `brief_file`, `route_preference`,
`em_rationale`, `em_size`, `stop_after` ("plan" parks the run after planning and is refused on a sizing recorded XS; "none" clears the stop on a resumed run), `chatty`, `cross_repo_approved`, `supersedes`, `writes`, `add_writes`), and
`fire` (bool, default true: hand the run to `workflow.fire` with `expected=<sha256>`; false mints without starting),
`executor` (omitted: a Claude Code EM is handed the native `Workflow(...)` call in the reply (`native: true`, `native_call`) and nothing fires; any other host fires headless and the reply names `no_native_path: <host>`; an explicit `headless` from a Claude EM still fires and the reply carries `headless_by_choice`; `claude` fires the claude executor), and `backend` (omitted: use the authenticated EM's provider; an explicit backend must match it).
Completion defaults to the submitting session UUID; notify_to explicitly overrides it.
A PM verbatim that refers to earlier turns is submitted unchanged in `ask`, with `em_context` naming the referent.
An empty params object reads the object in `.coordinator-local/em-submit.json` under the repo; a missing file
is created as an empty-ask scaffold and refused as `bad-request` naming that path, a non-object file likewise.
The default Vibe request uses the verified EM's launch worktree for staging, mint and fire.
Non-empty params may name an explicit destination.

`after_run` ({run_id, kind?, repo?} or a list; kinds run_end, run_landed, commit_landed with `ref`; a run id may be `spool:<id>`)
holds a single `ask` or `sizing` until those blockers clear, as does a live run whose writes overlap the submission's. A held
submission is stored with this call's backend, executor, notify_to, session and private engine, and the engine fires it with no caller session.

The Workflow runner's script byte cap applies only to a script the Workflow tool runs: a submission that fires headless
(`fire` true, `executor` headless, no native route taken) emits without it; a native, claude-executor, `fire: false` or held submission keeps it.

Reply, never empty: `{queued: true, spool_id, blockers}` for a held submission, `{run_id, script_path, sha256}` (plus `fire_args`, `detached_steps`, and `fire` when
`fire` is not false) or `{refused, reason}`. A fire that
is refused or raises after a successful submit keeps the run handle and adds `fire_error` naming the cause.
Receipts also expose `fire_id` (null if absent), `fire_state`, `next_action`, and `advice`.

Spec backlink: docs/plans/2026-11/2026-11-07-7402bb-2-engine-ask-op-side-submit.md § C1
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops.workflow_fire.backends import BACKENDS
from coordinator_core.ops.workflow_fire.native_route import NativeRoute
from coordinator_core.session import record_homes

CANONICAL_PARAMS_PATH = ".coordinator-local/em-submit.json"
_SCAFFOLD = {"ask": "", "ask_source": "pm", "em_context": ""}

_EXTRA_KEYS = (
    "em_context", "context", "brief", "brief_file", "route_preference", "em_rationale", "em_size",
    "stop_after", "chatty", "cross_repo_approved", "supersedes", "writes", "add_writes", "resume_run_id", "resume_in_place", "takeover", "fresh", "after_run",
    "preminted_run_id",
)
_KNOWN_KEYS = frozenset(
    ("ask", "sizing", "ask_source", "session_id", "caller", "cwd", "repo", "agent_id", "fire", "notify_to", "executor", "backend", "private_engine", "worker_families", *_EXTRA_KEYS)
)


def _present(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _interactive_vibe_binding(repo_root: Optional[Path], raw_sid: str) -> Optional[tuple[str, str]]:
    from coordinator_core.ops.workflow_fire import authority
    from coordinator_core.session import core, host_session_registry

    principal = authority.caller_principal(str(repo_root) if repo_root else None)
    if not principal.session_id or core.canonical_session_env_value("VIBE_SESSION_ID", raw_sid) != principal.session_id:
        return None
    if principal.role not in ("unknown", "em"):
        return None
    # Recheck the interactive host even if the registry already classifies this caller as EM.
    adopted = authority._adopt_interactive_mistral(principal._replace(role="unknown"))
    if adopted.role != "em":
        return None
    row = host_session_registry.lookup(adopted.session_id)
    if row is None or row["provider"] != "mistral" or row.get("role") != "em":
        return None
    return adopted.session_id, row["cwd"]


def _interactive_em_family(repo_root: Optional[Path], claimed_sid: Optional[str] = None) -> Optional[tuple[str, str]]:
    """(session id, backend family) of the invoking interactive Muse, Grok, Claude or Vibe EM, else None; Vibe
    binds through `VIBE_SESSION_ID` and the verified interactive binding and names `mistral`."""
    from coordinator_core.ops.dispatch_emit.em_family import interactive_em_family
    from coordinator_core.session.caller_env import effective_caller_env

    found = interactive_em_family(repo_root, claimed_sid)
    if found is not None:
        return found
    if raw_sid := effective_caller_env().get("VIBE_SESSION_ID"):
        binding = _interactive_vibe_binding(repo_root, raw_sid)
        if binding is not None and (claimed_sid is None or claimed_sid == binding[0]):
            return binding[0], "mistral"
    return None


def _registered_host(session_id: str) -> dict | None:
    from coordinator_core.session import external_registry

    try:
        row = external_registry.lookup(session_id)
        if row is not None:
            return row
        from coordinator_core.session import host_session_registry

        return host_session_registry.lookup(session_id)
    except (ImportError, OSError, ValueError, TypeError):
        return None


def _vendor_em_family(repo_root: Optional[Path], claimed_sid: Optional[str] = None) -> Optional[tuple[str, str]]:
    """(session id, backend family) named by an authenticated EM session's own vendor, else None.

    The parity leg for a native EM (e.g. a Mistral Vibe harness) carrying no MUSE/GROK/VIBE
    binding: the session must resolve through `caller_principal` as an EM, a claimed session id
    must equal it, and the family is the carried `COORDINATOR_AGENT_VENDOR` or, when the caller
    carries none, the registry row's provider. A carried vendor that names no backend family
    governs and leaves the identity unresolved, as does a caller that is not an EM.
    """
    from coordinator_core.ops.workflow_fire.authority import caller_principal

    principal = caller_principal(str(repo_root) if repo_root else None)
    if not principal.session_id or principal.role != "em":
        return None
    if claimed_sid is not None and claimed_sid != principal.session_id:
        return None
    vendor = principal.env.get("COORDINATOR_AGENT_VENDOR")
    if not (isinstance(vendor, str) and vendor.strip()):
        row = _registered_host(principal.session_id)
        vendor = row.get("provider") if isinstance(row, dict) else None
    if isinstance(vendor, str) and vendor in BACKENDS:
        return principal.session_id, vendor
    return None


def _with_bound_identity(params: dict, repo_root: Optional[Path]) -> dict:
    """Resolve an omitted identity from a bound launch grant, native Codex or an interactive EM.

    An omitted `caller` can bind to the authenticated EM's family regardless of `backend`.
    If the supplied `session_id` resolves no interactive or vendor EM, a valid
    `HEADLESS_EM_TOKEN_ENV` grant can bind the launcher session and family.
    """
    from coordinator_core.session.caller_env import effective_caller_env
    from coordinator_core.ops.workflow_fire.headless_em_grant import (
        HEADLESS_EM_FAMILIES, HEADLESS_EM_TOKEN_ENV, headless_em_grant_matches,
    )

    env = effective_caller_env()
    sid = params.get("session_id")
    if _present(sid):
        if not _present(params.get("caller")) and HEADLESS_EM_TOKEN_ENV not in env:
            claimed_sid = sid.strip()
            binding = _interactive_em_family(repo_root, claimed_sid) or _vendor_em_family(repo_root, claimed_sid)
            if binding is not None:
                _, family = binding
                params = dict(params, caller=f"{family}-em")
        if not _present(params.get("caller")):
            token = env.get(HEADLESS_EM_TOKEN_ENV)
            env_sid = env.get("COORDINATOR_SESSION_ID")
            if isinstance(token, str) and token.strip() and isinstance(env_sid, str) and env_sid.strip():
                clean_sid = env_sid.strip()
                family = next((f for f in HEADLESS_EM_FAMILIES if headless_em_grant_matches(env, clean_sid, f)), None)
                if family is not None:
                    params = dict(params, session_id=clean_sid, caller=f"{family}-em")
        if repo_root is not None and not _present(params.get("cwd")):
            root = Path(repo_root)
            return dict(params, cwd=str(root.parent if root.name == ".git" else root))
        return params
    from coordinator_core.session.core import in_warm_served_request

    env_sid = env.get("COORDINATOR_SESSION_ID")
    native_sid = env.get("CODEX_THREAD_ID")
    warm_agy_alias = (in_warm_served_request() and env.get("ANTIGRAVITY_CONVERSATION_ID") == env_sid
                      and HEADLESS_EM_TOKEN_ENV not in env)
    cold_native_alias = (isinstance(env_sid, str) and bool(env_sid.strip()) and native_sid == env_sid
                         and HEADLESS_EM_TOKEN_ENV not in env)
    warm_stamped_alias = in_warm_served_request() and HEADLESS_EM_TOKEN_ENV not in env
    if isinstance(env_sid, str) and env_sid.strip() and not (cold_native_alias or warm_agy_alias or warm_stamped_alias):
        family = next((f for f in HEADLESS_EM_FAMILIES if headless_em_grant_matches(env, env_sid, f)), None)
        if family is None:
            return params
    elif native_sid:
        env_sid = native_sid
        from coordinator_core.ops.workflow_fire.authority import caller_principal

        principal = caller_principal(str(repo_root) if repo_root else None)
        if principal.session_id != env_sid or principal.role != "em":
            return params
        if cold_native_alias:
            registration = _registered_host(env_sid)
            if not registration or registration.get("provider") != "codex" or registration.get("role") != "em":
                return params
        family = "codex"
    else:
        interactive = _interactive_em_family(repo_root) or _vendor_em_family(repo_root)
        if interactive is None:
            return params
        env_sid, family = interactive
    filled = dict(params, session_id=env_sid)
    if not (isinstance(params.get("caller"), str) and params["caller"].strip()):
        filled["caller"] = f"{family}-em"
    if not (isinstance(params.get("cwd"), str) and params["cwd"].strip()) and repo_root is not None:
        filled["cwd"] = str(repo_root)
    return filled


def _spool_unresolved(params: dict, repo_root: Optional[Path], missing: list) -> Optional[str]:
    """Record an identity-unresolved submit through the ask spool and return its spool_id; None when no ask is
    carried, no root resolves or the write fails. The entry is not a hook payload, so no drain mints it."""
    if repo_root is None or not (_present(params.get("ask")) or params.get("sizing")):
        return None
    from coordinator_core.ask_spool import record

    root = Path(repo_root)
    root = root.parent if root.name == ".git" else root
    try:
        raw = json.dumps({"identity_unresolved": list(missing), "params": params}, default=str,
                         ensure_ascii=False).encode("utf-8")
        sid = params.get("session_id")
        spool_id, _ = record.spool_ask(
            str(root), raw, session_id=sid.strip() if _present(sid) else "",
            reason="identity-unresolved", op="engine_ask.submit",
            header_extra={"identity_unresolved": list(missing)},
        )
    except (OSError, ValueError, TypeError):
        return None
    return spool_id


def _caller_family(caller: object) -> Optional[str]:
    """The backend family named by `caller` (`grok` or `grok-em`); None when it names none."""
    if not isinstance(caller, str):
        return None
    name = caller.strip().lower()
    name = name[:-3] if name.endswith("-em") else name
    return name if name in BACKENDS else None


def _prepared_scaffold(worktree: Path) -> dict:
    """The scaffold plus the caller's own `session_id` (and `caller`, `cwd`) when the invoking session resolves.

    The id is the one `require_submission_em` compares against, so staging it grants nothing the caller
    could not state itself; an unresolved session stages nothing and the gates refuse as before.
    """
    from coordinator_core.ops.workflow_fire.authority import caller_principal

    try:
        principal = caller_principal(str(worktree))
    except Exception:
        return dict(_SCAFFOLD)
    if not principal.session_id:
        return dict(_SCAFFOLD)
    env = principal.env
    family = env.get("COORDINATOR_AGENT_PROVIDER") or (
        "codex" if env.get("CODEX_THREAD_ID") else "agy" if env.get("ANTIGRAVITY_CONVERSATION_ID") else ""
    )
    prepared = {**_SCAFFOLD, "session_id": principal.session_id}
    if family:
        prepared["caller"] = f"{family}-em"
    prepared["cwd"] = str(worktree)
    return prepared


def _canonical_params(repo_root: Path) -> dict:
    """Load `.coordinator-local/em-submit.json` under the main worktree; a refusal dict names the path.

    `repo_root` is the op's common-dir key (`<worktree>/.git`) when served through the CLI.
    """
    worktree = repo_root.parent if repo_root.name == ".git" else repo_root
    path = worktree / CANONICAL_PARAMS_PATH
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as fh:
                json.dump(_prepared_scaffold(worktree), fh, indent=2)
        except OSError:
            pass
        return {"refused": "bad-request",
                "reason": f"No ask staged: set `ask` to the PM's words verbatim in {CANONICAL_PARAMS_PATH} with a file-edit tool (when they refer to earlier turns, also set `em_context` to name the referent), then run this same command again."}
    except (OSError, ValueError) as exc:
        return {"refused": "bad-request",
                "reason": f"No params given and {CANONICAL_PARAMS_PATH} is unreadable ({type(exc).__name__}); write the params object there."}
    if not isinstance(loaded, dict):
        return {"refused": "bad-request", "reason": f"{CANONICAL_PARAMS_PATH} must hold a JSON object of params."}
    return {"params": loaded}


def _start_route(backend: Optional[str]) -> Optional[NativeRoute]:
    """trap: a non-Claude backend never takes the native route off the Claude launcher env; a Codex EM started from a Claude Code shell stays headless."""
    if backend is None:
        return None
    from coordinator_core.ops.workflow_fire import native_route
    from coordinator_core.session.caller_env import effective_caller_env

    route = native_route.resolve(effective_caller_env())
    if backend == "claude":
        return route
    if route.kind == native_route.NATIVE:
        return native_route.NativeRoute(native_route.HEADLESS, backend, f"{native_route.NO_NATIVE_PATH}: {backend}")
    return route


def _active_fire_for(reply: dict, cwd: object) -> Optional[str]:
    """The fire_id of a non-exited registry fire carrying this minted run_id (else the same script_path and sha256); None when none or the registry is unreadable."""
    from coordinator_core.ops.workflow_fire import fire

    try:
        registry = fire._registry_dir(cwd if isinstance(cwd, str) else None)
        records = fire._list_records(registry)
    except Exception:
        return None
    run_id = reply.get("run_id")
    for record in records:
        if run_id:
            same = record.get("run_id") == run_id
        else:
            same = record.get("script_path") == reply["script_path"] and record.get("sha256") == reply["sha256"]
        if not same or not isinstance(record.get("fire_id"), str):
            continue
        try:
            state = fire._refresh_record_state(record).get("state")
        except Exception:
            state = record.get("state")
        if state != "exited":
            return record["fire_id"]
    return None


_PATH_TOKEN = re.compile(r"[A-Za-z0-9_.\-/\\]+\.[A-Za-z0-9]+")
_WRITES_INLINE = re.compile(r"^\s*(?:-\s*)?writes:\s*\[([^\]]*)\]", re.MULTILINE)
_WRITES_BLOCK = re.compile(r"^[ \t]*writes:[ \t]*\n((?:[ \t]*-[ \t]*\S+[ \t]*\n?)+)", re.MULTILINE)
_SPEC_ROOTS = ("docs/plans/", record_homes.home_rel("sizings") + "/")


def _spec_writes(root: Path, rel: str) -> list:
    """The `writes:` paths a plan or sizing file declares; empty for any other path or an unreadable file."""
    if not rel.startswith(_SPEC_ROOTS) or not rel.endswith((".md", ".yaml", ".yml")):
        return []
    try:
        text = (root / rel).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return []
    found: list = []
    for match in _WRITES_INLINE.finditer(text):
        found += [part.strip().strip("'\"") for part in match.group(1).split(",")]
    for match in _WRITES_BLOCK.finditer(text):
        found += [line.strip().lstrip("-").strip().strip("'\"") for line in match.group(1).splitlines()]
    return [p for p in found if p]


def _named_draft_paths(root: Path, ask: object) -> list:
    """Existing repo files the ask text names, plus the `writes:` of a plan or sizing it names."""
    from coordinator_core.ops.dispatch_emit.kept_work import _norm

    if not isinstance(ask, str):
        return []
    named: dict = {}
    for token in _PATH_TOKEN.findall(ask):
        rel = _norm(token)
        if rel is not None and (root / rel).is_file():
            named.setdefault(rel, None)
            for declared in _spec_writes(root, rel):
                declared = _norm(declared)
                if declared is not None and (root / declared).is_file():
                    named.setdefault(declared, None)
    return list(named)


def _dirty_among(root: Path, paths: list) -> set:
    """The subset of `paths` the worktree shows modified or untracked; one scoped status, in process when the gate allows."""
    from coordinator_core.git.scoped_worktree_status import scoped_worktree_status

    snap = scoped_worktree_status(root, paths, [], [])
    if snap is not None:
        return set(snap[0]) & set(paths)
    from coordinator_core.git.run import run_git

    result = run_git(["--no-optional-locks", "--literal-pathspecs", "status", "--porcelain", "-z",
                      "--untracked-files=all", "--", *paths], cwd=str(root))
    if result.returncode != 0:
        return set()
    dirty: set = set()
    entries = iter(result.stdout.split("\0"))
    for entry in entries:
        if len(entry) > 3:
            dirty.add(entry[3:].replace("\\", "/"))
            if entry[0] in "RC":
                next(entries, None)
    return dirty & set(paths)


def _record_named_draft(reply: dict, params: dict) -> None:
    """Record the dirty draft paths the ask names as the run's `adopted_draft`; a miss never fails the submit."""
    run_id = reply.get("run_id")
    cwd = params.get("cwd")
    if not (isinstance(run_id, str) and run_id and isinstance(cwd, str) and cwd.strip()):
        return
    try:
        from coordinator_core.ops.dispatch_emit import ask_contract
        from coordinator_core.ops.dispatch_emit.adopted_draft import record_adoption
        from coordinator_core.ops.dispatch_emit.kept_work import fingerprint

        root = Path(cwd)
        run_json = ask_contract.record_dir(root, run_id) / "run.json"
        if not run_json.is_file():
            return
        named = _named_draft_paths(root, params.get("ask"))
        dirty = sorted(_dirty_among(root, named)) if named else []
        prints = {rel: blob for rel in dirty if (blob := fingerprint(root, rel))}
        if prints:
            record_adoption(root, run_json, prints)
    except Exception as exc:
        import sys

        print(f"engine_ask.submit: adopted-draft record skipped: {type(exc).__name__}: {exc}", file=sys.stderr)


def _sizing_refire_receipt(params: dict, repo_root: Optional[Path]) -> dict:
    """`{"stop_after": "plan"}` for a sizing submit naming no `stop_after` whose halted run (the run the refire
    resumes) holds a live stop-after marker itself or through its lineage; `{}` otherwise. A call's own
    `stop_after` is the EM's clear and is never overridden."""
    sizing = params.get("sizing")
    base = params.get("cwd") if _present(params.get("cwd")) else repo_root
    if not _present(sizing) or _present(params.get("stop_after")) or base is None or params.get("fresh") is True:
        return {}
    root = Path(base)
    root = root.parent if root.name == ".git" else root
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    try:
        run_id = halted_run.halted_run_to_resume(root, str(sizing).strip())
    except (ValueError, OSError):
        return {}
    if not run_id:
        return {}
    stop_after = halted_run.named_effective_stop_after(ask_contract.record_dir(root, run_id), None)
    return {"stop_after": stop_after} if stop_after else {}


def _named_resume_preflight(params: dict, repo_root: Optional[Path]) -> tuple[Optional[dict], dict]:
    """(refusal, receipt fields) for a submit naming `resume_run_id`, decided before any gate mints.

    The named run must bind: a readable marker of status halted or resumed with a recorded sizing and no
    live resumer (`halted_run.named_halt_sizing`), and an engine stamp equal to the running engine unless
    `resume_in_place` is true. A refusal names the run and writes nothing. The receipt carries
    `resumed_from`, the marker's `sizing_rel` and the effective `stop_after` (the param, else the named
    run's live park marker). A submit naming no run, or submitting a `sizing`, is `(None, {})` except that a
    sizing submit carries the halted run's lineage `stop_after` (`_sizing_refire_receipt`)."""
    named = params.get("resume_run_id")
    if params.get("fresh") is True and _present(named):
        return {"refused": "gate-refused",
                "reason": "`fresh: true` mints a new run and `resume_run_id` resumes a halted one; they contradict. "
                          "Next: drop `resume_run_id` to mint fresh, or drop `fresh` to resume."}, {}
    if not (isinstance(named, str) and named.strip()) or _present(params.get("sizing")):
        return None, _sizing_refire_receipt(params, repo_root)
    named = named.strip()
    base = params.get("cwd") if _present(params.get("cwd")) else repo_root
    if base is None:
        return {"refused": "gate-refused",
                "reason": f"Submit naming resume_run_id {named} has no cwd to read its record from. Next: pass cwd."}, {}
    root = Path(base)
    root = root.parent if root.name == ".git" else root
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr

    sizing_rel, why = halted_run.named_halt_sizing(root, named)
    if why:
        return {"refused": "gate-refused", "reason": why}, {}
    rd = ask_contract.record_dir(root, named)
    prior, current = halted_run.ran_under_engine(rd), hrr.engine_sha()
    if prior and current and prior != current and params.get("resume_in_place") is not True:
        return {"refused": "gate-refused",
                "reason": f"Run {named} ran under another engine. Next: resubmit with `resume_in_place: true` to resume it, "
                          "or submit its `sizing` to mint a fresh run."}, {}
    receipt = {"resumed_from": named, "sizing_rel": sizing_rel}
    stop_after = halted_run.named_effective_stop_after(rd, params.get("stop_after"))
    if stop_after is not None:
        receipt["stop_after"] = stop_after
    return None, receipt


def _preminted_preflight(params: dict, repo_root: Optional[Path]) -> tuple[Optional[dict], dict]:
    """(refusal, receipt fields) for a submit naming `preminted_run_id`, decided before any gate mints.

    The id must be the reserved child a staged-run `workflow.revise stop_after=plan` parked: a `sizing` submit
    whose id has the sizing's `warp-<stem>-<stamp>` shape, a run record carrying `resumed_from` and the same
    `sizing_rel`, not yet emitted (no manifest). A refusal names the failed check and writes nothing. The
    receipt carries `resumed_from`, `sizing_rel` and the child's `stop_after`. A submit naming no id is `(None, {})`."""
    named = params.get("preminted_run_id")
    if named is None:
        return None, {}

    def refuse(why: str) -> tuple[dict, dict]:
        return {"refused": "gate-refused", "reason": f"preminted_run_id {named!r}: {why}"}, {}

    if not _present(named):
        return {"refused": "bad-request", "reason": "preminted_run_id must be a non-empty run id."}, {}
    named = named.strip()
    sizing = params.get("sizing")
    if not _present(sizing) or _present(params.get("ask")):
        return refuse("takes a `sizing` submit (the reserved plan-only child's sizing), not an `ask`.")
    if any(_present(params.get(k)) or params.get(k) for k in ("resume_run_id", "resume_in_place")):
        return refuse("cannot be combined with resume_run_id or resume_in_place.")
    base = params.get("cwd") if _present(params.get("cwd")) else repo_root
    if base is None:
        return refuse("has no cwd to read its record from. Next: pass cwd.")
    root = Path(base)
    root = root.parent if root.name == ".git" else root
    from coordinator_core.ops.dispatch_emit import ask_contract, op
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit import run_token

    sizing_rel = run_token.normalize_sizing_rel(root, sizing.strip()) or sizing.strip()
    try:
        op._preminted_run_id(named, sizing_rel)
        rd = ask_contract.record_dir(root, named)
    except ValueError as exc:
        return refuse(f"{exc}. Next: submit the `next.call` the staged run's workflow.revise returned.")
    run = rl.read_run(rd) if rd.is_dir() else None
    if run is None:
        return refuse("names no reserved run record. Next: run workflow.revise stop_after=plan on the staged run and submit its next.call.")
    parent = run.get(rl.RESUMED_FROM_FIELD)
    if not _present(parent):
        return refuse("is no reserved child: its record carries no resumed_from.")
    if (rd / "manifest.json").exists():
        return refuse("is already emitted (it holds a manifest); it is not a reserved child.")
    recorded = run.get("sizing_rel")
    if not _present(recorded) or (run_token.normalize_sizing_rel(root, recorded) or recorded) != sizing_rel:
        return refuse(f"is reserved for sizing {recorded!r}, not {sizing_rel!r}.")
    receipt = {"resumed_from": parent, "sizing_rel": sizing_rel}
    if ask_contract.stop_after_plan_live(rd):
        receipt["stop_after"] = ask_contract.STOP_AFTER_PLAN
    return None, receipt


def _vibe_submit_worktree(session_id: str, launch_cwd: str, repo_root: Optional[Path]) -> Optional[Path]:
    from coordinator_core.bash_guards._write_bump_session_start import read_session_start_record
    from coordinator_core.git.repo_root import show_toplevel

    anchor = read_session_start_record(session_id, cwd=str(repo_root) if repo_root else None) or launch_cwd
    path = Path(anchor)
    root = show_toplevel(anchor) if path.is_absolute() and path.is_dir() else None
    return Path(root) if root else None


def _xs_writes_early_refusal(params: dict, repo_root: Optional[Path]) -> Optional[str]:
    """Refuse an empty-footprint XS sizing at SUBMIT, with the fire gate's own message,
    so the fire never burns on it (peer ruling lo-10, 2026-12-02: keep the footprint
    contract, refuse early). Best-effort: an unreadable sizing or an unresolvable arm
    leaves the fire's gate as the backstop."""
    sizing_rel = params.get("sizing")
    if not isinstance(sizing_rel, str) or not sizing_rel.strip():
        return None
    root = None
    for key in ("repo", "cwd"):
        if isinstance(params.get(key), str) and params[key].strip():
            root = Path(params[key])
            break
    if root is None:
        root = repo_root
    if root is None:
        return None
    try:
        from coordinator_core.ops.dispatch_emit.sizing_fire import load_sizing, resolve_arm, xs_writes_refusal
        sizing = load_sizing(Path(root), sizing_rel)
        arm = resolve_arm(sizing)
    except Exception:  # noqa: BLE001 -- early leg only; the fire gate owns the loud verdict
        return None
    declared = [w for key in ("writes", "add_writes") if isinstance(params.get(key), list) for w in params[key]]
    return xs_writes_refusal(arm, sizing, declared or params.get("writes"))


def _xs_stop_after_early_refusal(params: dict, repo_root: Optional[Path]) -> Optional[str]:
    """Refuse `stop_after: plan` on a sizing recorded XS at SUBMIT, before any run is minted.

    The sizing is `params.sizing`, else the one the halt marker of `resume_run_id` records. Best-effort:
    an unreadable sizing or marker leaves the later gates to refuse."""
    if params.get("stop_after") != "plan":
        return None
    root = None
    for key in ("repo", "cwd"):
        if isinstance(params.get(key), str) and params[key].strip():
            root = Path(params[key])
            break
    if root is None:
        root = repo_root
    if root is None:
        return None
    sizing_rel = params.get("sizing")
    try:
        if not _present(sizing_rel):
            named = params.get("resume_run_id")
            if not _present(named):
                return None
            from coordinator_core.ops.dispatch_emit.halted_run import named_halt_sizing

            sizing_rel, why = named_halt_sizing(Path(root), named.strip())
            if why or not _present(sizing_rel):
                return None
        from coordinator_core.ops.dispatch_emit.sizing_fire import load_sizing, xs_stop_after_refusal

        return xs_stop_after_refusal(load_sizing(Path(root), sizing_rel), params["stop_after"])
    except Exception:  # noqa: BLE001 -- early leg only; the hook's own gate is the backstop
        return None


def _fire_state(reply: dict) -> str:
    fired = reply.get("fire")
    if "refused" in reply:
        return "refused"
    if reply.get("status") == "emit_pending":
        return "emit_pending"
    if reply.get("queued"):
        return "blocked"
    if isinstance(fired, dict):
        if fired.get("refused"):
            return "refused"
        if fired.get("state") == "indeterminate" or reply.get("fire_error"):
            return "indeterminate"
        if _present(fired.get("fire_id")):
            return "exited" if fired.get("state") == "exited" else "running"
    if _present(reply.get("active_fire_id")):
        return "running"
    if "fire_error" in reply:
        return "indeterminate"
    if reply.get("native"):
        return "native"
    return "minted"


START_ROUTE_MARKER = "start the run with "


def _start_call(run_id: str, *, recovery: bool = False) -> str:
    """The `dispatch.minted_run` start call for a minted run: the route a reply's `next_action` names once."""
    from coordinator_core.ops.dispatch_emit import minted_run

    initial = '' if recovery else ',"initial_only":true'
    return f'{minted_run.OP_NAME} {{"run_id":"{run_id}","action":"{minted_run.ACTION_START}"{initial}}}'


def _guidance(reply: dict) -> None:
    state = _fire_state(reply)
    fired = reply.get("fire")
    fired = fired if isinstance(fired, dict) else {}
    run_id = reply.get("run_id")
    fire_id = fired.get("fire_id") if _present(fired.get("fire_id")) else reply.get("active_fire_id")
    fire_id = fire_id if _present(fire_id) else None
    ids = f"run {run_id}, fire {fire_id}" if fire_id else f"run {run_id}"
    if state == "running":
        action = f"Wait for the completion wake for {ids}."
        advice = "Execution is already in progress."
    elif state == "exited":
        action = f"Read the outcome of {ids} with workflow.fire_status {json.dumps({'fire_id': fire_id})}"
        advice = "Execution has exited."
    elif state == "indeterminate":
        error = fired.get("error")
        data = error.get("data") if isinstance(error, dict) else None
        key = data.get("dispatch_key") if isinstance(data, dict) else None
        if _present(key):
            status = {"key": key}
            pid, boot_ns = data.get("engine_pid"), data.get("engine_boot_ns")
            if type(pid) is int and type(boot_ns) is int:
                status["expect_engine"] = {"pid": pid, "boot_ns": boot_ns}
            action = f"Reconcile {ids} before taking any execution action with warm.request_status {json.dumps(status)}"
        elif fire_id:
            action = f"Reconcile {ids} with workflow.fire_status {json.dumps({'fire_id': fire_id})}"
        elif START_ROUTE_MARKER in str(reply.get("fire_error")):
            action = f"Start the run with {str(reply['fire_error']).split(START_ROUTE_MARKER, 1)[1]}."
        else:
            action = f"Check existing workflow fire records for {ids} before retrying."
        advice = "The launch outcome is unknown."
    elif state == "emit_pending":
        action = f"Retry after {reply.get('retry_after')}s: {_start_call(run_id)}."
        advice = "The emit is still running; the run is minted and nothing is lost."
    elif state == "native":
        action = f"Run native_call in this session for {ids}."
        advice = "This host starts the workflow through its native Workflow tool."
    elif state == "refused":
        cause = reply.get("reason") or fired.get("reason") or reply.get("refused") or fired.get("refused")
        if fired.get("refused") and "refused" not in reply and reply.get("run_id"):
            action = f"Start the run with {_start_call(reply['run_id'], recovery=True)} once the refusal is resolved: {cause}."
        else:
            action = f"Resolve the refusal: {cause}."
        advice = "This request was refused. A PM ask that refers to earlier turns is resubmitted unchanged with `em_context` naming the referent."
    elif state == "blocked":
        blockers = json.dumps(reply.get("blockers") or [])
        action = f"Wait for the engine to clear the blockers for spool {reply.get('spool_id')}: {blockers}."
        advice = "The engine owns the queued submission."
    elif not reply.get("fire_params"):
        action = f"Start the run with {_start_call(run_id)}."
        advice = "The run is minted and not started."
    else:
        action = f"Start {ids} once with workflow.fire using this reply's fire_params."
        advice = "The run is minted and ready to start."
    reply.update(fire_id=fire_id, fire_state=state, next_action=action, advice=advice)


#: Submit params that name an existing run or plan; the XS shortcut never applies to them.
_NO_SCOUT_PARAMS = ("sizing", "resume_run_id", "resume_in_place", "takeover", "supersedes", "after_run")


def _supply_xs_scout_values(reply: dict, params: dict, repo_root: Optional[Path]) -> None:
    """Add `args.scout_values` to the run's `fire_args` when cheap local facts say the raw PM ask is XS.

    Deterministic and agent-free (`xs_scout_values`: named paths, line counts, one `git grep`, adjacent tests);
    an ambiguous ask, a relayed ask, a planned sizing or a resume adds nothing, so the size agent runs.
    """
    ask = params.get("ask")
    fire_args = reply.get("fire_args")
    if not _present(ask) or not isinstance(fire_args, dict) or not fire_args:
        return
    if params.get("ask_source") == "relayed" or any(params.get(k) for k in _NO_SCOUT_PARAMS):
        return
    from coordinator_core.ops.dispatch_emit.ask_contract import SCOUT_VALUES_ARG
    from coordinator_core.ops.dispatch_emit.xs_scout_values import xs_scout_values

    if SCOUT_VALUES_ARG in fire_args:
        return
    root = params.get("cwd") or repo_root
    values = xs_scout_values(str(root), ask) if root else None
    if values:
        reply["fire_args"] = {**fire_args, SCOUT_VALUES_ARG: values}


def _is_notice_reply(reply: dict) -> bool:
    """True for a reply whose ``script_path`` is the hook's ``minted-notice-*`` script and that names a run."""
    script, run_id = reply.get("script_path"), reply.get("run_id")
    return bool(isinstance(script, str) and isinstance(run_id, str) and run_id
                and Path(script).name.startswith("minted-notice-") and script.endswith(".workflow.mjs"))


def _own_start_route(reply: dict, params: dict, repo_root: Optional[Path]) -> Optional[str]:
    """Point a reply whose ``script_path`` is the hook's ``minted-notice-*`` script at the run's own start script.

    Sets ``script_path``, ``sha256`` and ``fire_args`` from ``minted_run._start`` (no script wait: the submit op's
    budget holds no sleep). Returns the refusal text when the run cannot start yet, else None; a reply that is
    not a notice with a run id is left as is."""
    if not _is_notice_reply(reply):
        return None
    run_id = reply["run_id"]
    from coordinator_core.ops.dispatch_emit import minted_run

    call = _start_call(run_id)
    try:
        started = minted_run._start(Path(params.get("cwd") or repo_root), run_id, wait=False)
    except Exception as exc:  # noqa: BLE001 - the minted run survives; the reply names the start call
        return f"{type(exc).__name__}: {exc}; {START_ROUTE_MARKER}{call}"
    if started.get("status") == minted_run.STATUS_EMIT_PENDING:
        reply.pop("script_path", None)
        reply.pop("sha256", None)
        reply["status"], reply["retry_after"] = started["status"], started.get("retry_after")
        return str(started.get("refusal"))
    route = started.get("fire_params")
    if not started.get("ok") or not isinstance(route, dict):
        return f"{started.get('refusal') or 'no fire route for the run'}; {START_ROUTE_MARKER}{call}"
    reply["script_path"], reply["sha256"], reply["fire_args"] = route["script_path"], route["expected"], route["args"]
    return None


@register_op("engine_ask.submit")
def _engine_ask_submit(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Submit once through the existing gates and derive guidance from the resulting receipt."""
    from coordinator_core.session.caller_env import effective_caller_env
    from coordinator_core.session.engine_fire_caller import engine_fire_refusal

    if refusal := engine_fire_refusal("engine_ask.submit", effective_caller_env()):
        return {"refused": "bad-request", "reason": f"caller refused: {refusal}"}
    from coordinator_core.ops.dispatch_emit.worker_family_constraint import (
        WorkerFamilyForbidden, bind_ask_forbid, repo_file_forbid,
    )

    try:
        ask_set = set()
        if isinstance(params, dict):
            raw = params.get("worker_families")
            if raw:
                with bind_ask_forbid(raw):
                    from coordinator_core.ops.dispatch_emit.worker_family_constraint import ask_forbidden

                    ask_set |= set(ask_forbidden())
            roots = [repo_root] + [Path(params[k]) for k in ("repo", "cwd") if isinstance(params.get(k), str) and params[k].strip()]
            for root in roots:
                if root is not None:
                    ask_set |= set(repo_file_forbid(Path(root)))
        with bind_ask_forbid(sorted(ask_set)):
            reply = _submit_reply(params, repo_root)
    except WorkerFamilyForbidden as exc:
        return {"refused": exc.code, "reason": exc.reason}
    _guidance(reply)
    return reply


def _submit_reply(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Submit one ask or sizing through the shared gates; see the module docstring for the wire contract."""
    from coordinator_core.hooks._engine_ask_gates import submit_ask

    if not isinstance(params, dict):
        return {"refused": "bad-request", "reason": "engine_ask.submit takes an object of params."}
    if repo_root is not None and repo_root.name == ".git":
        repo_root = repo_root.parent
    vibe_sid = None
    evaluate = None
    if not params:
        from coordinator_core.session.caller_env import effective_caller_env

        if raw_sid := effective_caller_env().get("VIBE_SESSION_ID"):
            binding = _interactive_vibe_binding(repo_root, raw_sid)
            if binding is None:
                return {"refused": "gate-refused", "reason": "Default Vibe submit requires a verified interactive Vibe EM."}
            vibe_sid, launch_cwd = binding
            repo_root = _vibe_submit_worktree(vibe_sid, launch_cwd, repo_root)
            if repo_root is None:
                return {"refused": "gate-refused", "reason": "No Git worktree for this Vibe session's launch binding."}

            from coordinator_core.hooks.submit_engine_ask import evaluate as evaluate_hook

            def evaluate(payload):
                # Keep the gate's own-repo check on the verified launch root for adoption-only sessions.
                return evaluate_hook({**payload, "env": {"CLAUDE_PROJECT_DIR": str(repo_root)}})

    if not params and repo_root is not None:
        canonical = _canonical_params(Path(repo_root))
        if "refused" in canonical:
            return canonical
        params = canonical["params"]
    if "source" in params and "ask_source" not in params:
        params = {("ask_source" if key == "source" else key): value for key, value in params.items()}
    unknown = sorted(set(params) - _KNOWN_KEYS)
    if unknown:
        return {
            "refused": "bad-request",
            "reason": f"Unknown param(s): {', '.join(unknown)}. Accepted: {', '.join(sorted(_KNOWN_KEYS))}.",
        }
    for selector in ("session_id", "caller"):
        if selector in params and not _present(params[selector]):
            return {"refused": "bad-request", "reason": f"{selector} must be a non-empty string when supplied."}
    if vibe_sid is not None:
        if _present(params.get("session_id")) and params["session_id"].strip() != vibe_sid:
            return {"refused": "gate-refused", "reason": "The staged session must match the interactive Vibe EM."}
        params = dict(params, session_id=vibe_sid, cwd=str(repo_root), repo=str(repo_root))
        if not _present(params.get("caller")):
            params["caller"] = "mistral-em"
    identity = _with_bound_identity({}, repo_root) if vibe_sid is None else {
        "session_id": vibe_sid, "caller": "mistral-em", "cwd": str(repo_root),
    }
    session_id = identity.get("session_id")
    family = _caller_family(identity.get("caller"))
    claimed = params.get("session_id")
    mismatched = _present(claimed) and claimed.strip() != session_id
    if mismatched and not _present(params.get("caller")):
        # A verified launcher grant can replace a carried child conversation ID.
        rebound = _with_bound_identity({"session_id": claimed}, repo_root)
        mismatched = rebound.get("session_id") != session_id
    if not session_id or family is None or mismatched:
        from coordinator_core.ops.dispatch_emit.em_family import mixed_markers_unresolved

        refusal = {
            "refused": "bad-request", "routing_status": "routing-unresolved",
            "reason": (family is None and vibe_sid is None and mixed_markers_unresolved(repo_root))
            or "Identity unresolved: submit from an authenticated EM session with a verified session and provider.",
        }
        missing = [key for key, absent in (
            ("session_id", not session_id or mismatched), ("caller", family is None), ("backend", family is None),
        ) if absent]
        if spool_id := _spool_unresolved(params, repo_root, missing):
            refusal.update(spool_id=spool_id, missing=missing)
        return refusal
    params = {**identity, **params, "session_id": session_id}
    from coordinator_core.tui_status.session_status import admit_authenticated_request

    request_generation = None if params.get("agent_id") else admit_authenticated_request(repo_root, session_id)
    if not _present(params.get("caller")):
        params["caller"] = identity["caller"]
    if not _present(params.get("cwd")) and identity.get("cwd"):
        params["cwd"] = identity["cwd"]
    # Session UUIDs resolve through the owned external-host binding. Display
    # aliases may not yet be exported by the installed transport on this box.
    target = params.get("notify_to", params.get("session_id"))
    executor = params.get("executor", "headless")
    backend = params.get("backend", family)
    from coordinator_core.ops.dispatch_emit.worker_family_constraint import allowed, ask_forbidden, constrain

    if executor not in ("headless", "claude") or backend not in BACKENDS:
        return {"refused": "bad-request", "reason": f"executor must be headless or claude; backend must be {'|'.join(BACKENDS)}."}
    if "backend" in params and family is not None and backend != family:
        return {"refused": "bad-request",
                "reason": f"backend {backend!r} is not this EM's family ({family}); drop backend, the engine sets it."}
    if executor == "claude" and family != "claude":
        return {"refused": "bad-request",
                "reason": f"executor 'claude' is not this EM's family ({family}); drop executor, the engine sets it."}
    rerouted = None
    if "backend" in params or "executor" in params and executor == "claude":
        if not allowed(backend, repo_root):
            return {"refused": "worker-family-forbidden",
                    "reason": f"worker-family-forbidden: explicitly selected backend {backend!r} is forbidden."}
    else:
        backend, reason = constrain(family, repo_root, preference=("claude", "codex"))
        if reason is not None:
            rerouted = {"from": family, "to": backend, "reason": reason}
    if target is not None and (not isinstance(target, str) or not target.strip()):
        return {"refused": "bad-request", "reason": "notify_to must be a non-empty peer name."}
    if not isinstance(params.get("fire", True), bool):
        return {"refused": "bad-request", "reason": "fire must be a boolean (default true; false mints without starting)."}
    xs_stop_refusal = _xs_stop_after_early_refusal(params, repo_root)
    if xs_stop_refusal is not None:
        return {"refused": "gate-refused", "reason": xs_stop_refusal}
    xs_refusal = _xs_writes_early_refusal(params, repo_root)
    if xs_refusal is not None:
        return {"refused": "gate-refused", "reason": xs_refusal}
    unbound, named_receipt = _named_resume_preflight(params, repo_root)
    if unbound is not None:
        return unbound
    unbound, premint_receipt = _preminted_preflight(params, repo_root)
    if unbound is not None:
        return unbound
    named_receipt = {**named_receipt, **premint_receipt}
    private_spec = None
    if params.get("private_engine") is not None and backend is not None:
        from coordinator_core.ops.workflow_fire.headless import validate_private_engine_config

        try:
            if executor != "headless":
                raise ValueError("a private native engine requires the headless executor")
            private_spec = validate_private_engine_config(params["private_engine"], backend=backend)
        except ValueError as exc:
            return {"refused": "bad-request", "reason": str(exc)}
    route = _start_route(family)
    native_taken = (rerouted is None and params.get("fire", True) and "executor" not in params
                    and route is not None and route.kind == "native")
    headless_runner = bool(params.get("fire", True) and executor == "headless" and not native_taken)
    from dataclasses import asdict
    from coordinator_core.ops.workflow_fire.issued_deadline import (
        DeadlineRefused, bind_issued_run, current_issued_deadline,
    )

    bound = current_issued_deadline()
    if bound is not None:
        try:
            bound.remaining_ns()
        except DeadlineRefused as exc:
            return {"refused": exc.code, "reason": f"Issued submit deadline refused ({exc.code})."}
    queue_fire = {
        "backend": backend, "executor": executor, "notify_to": target,
        "em_family": family,
        "verified_em_route": {
            "version": 1, "session_id": session_id, "provider": family,
            **({"worker_provider": backend} if rerouted else {}),
        },
        "caller_session_id": params.get("session_id"), "private_engine": private_spec,
        "start": params.get("fire", True),
        "headless_runner": headless_runner,
    }
    if bound is not None:
        queue_fire["issued_deadline"] = asdict(bound)
    if request_generation is not None:
        queue_fire["request_generation"] = request_generation
    if ask_families := ask_forbidden():
        queue_fire["worker_families"] = ask_families
    reply = submit_ask(
        ask=params.get("ask"),
        sizing=params.get("sizing"),
        ask_source=params.get("ask_source", "relayed" if params.get("ask") else None),
        session_id=params.get("session_id"),
        caller=params.get("caller"),
        cwd=params.get("cwd"),
        repo=params.get("repo"),
        agent_id=params.get("agent_id"),
        require_em=True,
        evaluate=evaluate,
        extras={k: params.get(k) for k in _EXTRA_KEYS},
        queue_fire=queue_fire,
    )
    if rerouted and isinstance(reply, dict) and "refused" not in reply:
        reply["worker_family_rerouted"] = rerouted
    if isinstance(reply, dict) and reply.get("queued"):
        return reply
    if not isinstance(reply, dict) or (
        "refused" not in reply and not (reply.get("script_path") and reply.get("sha256"))
    ):
        return {
            "refused": "no-run",
            "reason": "Submission returned no emitted script and hash. Check existing run records before resubmitting.",
        }
    if "refused" in reply:
        return reply
    for key, value in named_receipt.items():
        reply.setdefault(key, value)
    if not params.get("fire", True) and _is_notice_reply(reply):
        reply.pop("script_path", None)
        reply.pop("sha256", None)
        _record_named_draft(reply, params)
        return reply
    if (start_refusal := _own_start_route(reply, params, repo_root)) is not None:
        reply.pop("script_path", None)
        reply.pop("sha256", None)
        if reply.get("status") != "emit_pending":
            reply["fire_error"] = start_refusal
        return reply
    _record_named_draft(reply, params)
    if bound is not None and reply.get("run_id") and reply.get("script_path"):
        bind_issued_run(params["cwd"], reply["run_id"], reply["script_path"], bound)
    if backend == "codex":
        from coordinator_core.ops.workflow_fire.headless_em_grant import registered_launch_observation
        from coordinator_core.session.caller_env import effective_caller_env

        observation = registered_launch_observation(effective_caller_env(), params.get("session_id"), params.get("cwd"))
        if observation:
            reply["launch_observation"] = observation
    active = _active_fire_for(reply, params.get("cwd")) if params.get("fire", True) else None
    if active is not None:
        reply["active_fire_id"] = active
        reply["note"] = (f"Fire {active} is already active for run {reply.get('run_id')}; no fire_params returned. "
                         "Reconcile that fire instead of firing again.")
        return reply
    _supply_xs_scout_values(reply, params, repo_root)
    fire_params = {"script_path": reply["script_path"], "expected": reply["sha256"], "notify_to": target,
                   "executor": executor, "backend": backend, "caller_session_id": params.get("session_id")}
    if private_spec is not None:
        fire_params["private_engine"] = private_spec
    if reply.get("fire_args"):
        fire_params["args"] = reply["fire_args"]
    if reply.get("run_id"):
        fire_params["run_id"] = reply["run_id"]
    if ask_families:
        fire_params["worker_families"] = ask_families
    reply["fire_params"] = fire_params
    if native_taken:
        from coordinator_core.ops.workflow_fire import native_route

        reply["native"] = True
        reply["native_call"] = native_route.native_call(
            reply["script_path"], fire_params.get("args"), reply.get("run_id") or reply["sha256"])
        return reply
    if route is not None and executor == "headless" and params.get("fire", True):
        if route.kind == "native":
            reply["headless_by_choice"] = {"host": route.host, "reason": route.reason}
        else:
            reply["no_native_path"] = route.reason
    if params.get("fire", True):
        from coordinator_core.ops.workflow_fire.op import _workflow_fire
        from coordinator_core.warm.sandboxed_spawn import SpawnIndeterminate

        try:
            reply["fire"] = _workflow_fire(
                fire_params, Path(params["cwd"])
            )
            fired = reply["fire"]
            if isinstance(fired, dict) and fired.get("refused"):
                reply["fire_error"] = f"{fired['refused']}: {fired.get('reason', '')}"
            elif not isinstance(fired, dict) or not isinstance(fired.get("fire_id"), str) or not fired["fire_id"].strip():
                reply["fire_error"] = "Requested fire returned no fire_id; reconcile the minted run before retrying."
            elif executor == "headless":
                # Keep the returned handle for reconciliation even when it names another delivery.
                for field, minted in (("run_id", reply.get("run_id")), ("script_sha256", reply["sha256"])):
                    if field in fired and minted is not None and fired[field] != minted:
                        reply["fire_error"] = (
                            f"Headless fire receipt {field} differs from the mint. "
                            "Reconcile the returned fire ID before retrying."
                        )
                        break
        except DeadlineRefused as exc:
            reply["fire_error"] = f"{exc.code}: issued deadline refused launch"
            reply["fire"] = {
                "refused": exc.code,
                "reason": f"Issued submit deadline refused launch ({exc.code}).",
                "run_id": reply.get("run_id"),
                "execution_started": False,
            }
            if reply.get("run_id"):
                try:
                    from coordinator_core.ask_spool.drain import _halt_minted_without_dispatch

                    _halt_minted_without_dispatch(
                        Path(params["cwd"]), reply["run_id"], params.get("session_id"), 0.0,
                        cause=exc.code, halted=exc.code,
                    )
                except Exception:
                    pass
        except SpawnIndeterminate as exc:
            reply["fire_error"] = str(exc)
            reply["fire"] = {"state": "indeterminate", "run_id": exc.run_id, "error": exc.error}
        except Exception as exc:  # the minted run survives an indeterminate launch
            reply["fire_error"] = f"{type(exc).__name__}: {exc}"
    return reply
