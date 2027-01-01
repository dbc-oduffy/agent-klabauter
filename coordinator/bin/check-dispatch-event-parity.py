#!/usr/bin/env python3
"""check-dispatch-event-parity.py: do hook-run's hooks.dispatch_event and production hook-dispatch.py agree on one payload.

Usage: check-dispatch-event-parity.py --event <Event> --fixture <json>
       check-dispatch-event-parity.py --corpus [--event <Event>] [--tree]

A fixture's top-level `_parity` object is never sent: `git` makes each side's cwd a git repo (and
compares the files each side writes there), `omit_session` sends no session_id, `dispatched_type`
records the agent as dispatched with that type. Both sides run with CLAUDE_PLUGIN_ROOT set.

`--tree` answers the native side from this checkout's `dispatch_event` in a child interpreter instead
of the installed hook-run, so drift shows before a publish; no hook-run binary is needed.
A SessionStart leg is matched on the payload's `source`, every other event's on `tool_name`.

Pipes the fixture to the production `hooks/scripts/hook-dispatch.py <Event>` of the coordinator
plugin and to the settings-home `hook-run --stdin-hook hooks.dispatch_event`, each side with its
own fresh session id (named in the payload and the side's environment alike) and its own temp cwd
outside any git tree, then compares the parsed stdouts
(empty == {}) after replacing each side's cwd and session id with fixed tokens. `__HOME__` in a
fixture expands to the running home directory. A native stderr that says it did not dispatch
fails the check, so silence on both sides never reads as parity.
A fixture's optional `_parity` object is not sent: `cwd: "git"` makes each side's cwd a fresh git
repo, runs both sides without CLAUDE_PROJECT_DIR and also compares the files each side left there;
`cut_after: <text>` ends the sent body right after the first occurrence of that text.
`git` makes each side's cwd a committed git repo and compares the names of the files each side left,
`omit_session` sends no session_id, `dispatched_type` records the agent as dispatched with that type.
The plugin root is CLAUDE_PLUGIN_ROOT, else installed_plugins.json, else `repos.content_root`.
Prints `parity: equal` and exits 0, `recorded: <leg>: <reason>` and exits 0 for a diff the ledger's
RECORDED_DIVERGENCES explains, else a unified diff and exit 1. Exit 2 is a typed refusal.
`--corpus` runs every payload in saved_corpus (event from hook_event_name), prints one line each and
`corpus: <N> payloads, <M> unexplained`, and exits 1 when M is not 0.
Production legs with no engine op (PRODUCTION_ONLY_LEGS) are named in the header with their
PRODUCTION_LEG_LEDGER reason: a diff they could have caused is a recorded divergence, never a pass.
A leg the ledger maps to a native op is not listed; a listed leg with no ledger entry fails the check.

Usage: check-dispatch-event-parity.py --applicability
Runs `hook-run --stdin-hook --when-applies=<leg> -- <python> <recorder>` for every reason-only ledger leg
on every saved_corpus payload and every applicability_cases.json row. Only when the filter skipped, the
real script runs from the plugin root on the same payload in an armed temp git repo: any stdout, or a
file added or changed under the temp cwd (but a pretooluse-config-abs-path-guard or preuse-write-dispatch
append to .coordinator-local/hook-friction.jsonl), is a wrong skip. A saved payload's script is compared only on events the manifest registers for that leg.
A `control` row's script must answer (stdout or any file change, the friction log included). A case labelled `run`
that was skipped, or `skip` that ran, is wrong. Legs with no script in the plugin, and
postuse-sendmessage-unimatrix-route, whose script sends outside the temp dir, are checked by label only.
Prints one line per wrong case,
then `applicability: <N> checks, <S> skipped, <W> wrong`; exit 1 when W is not 0, exit 2 when hook-run
does not know the mode.

Usage: check-dispatch-event-parity.py --script-legs
Runs each hosted plugin script (plugin_script_legs.SCRIPT_LEGS) directly and through the installed
hook-run on every script_leg_cases.json case and every saved_corpus payload the leg's rule admits,
twice each, after one unmeasured call per host lane. The script's deny reason, context or thread caps
must appear in the engine answer (as context where the engine makes a refusal advice), and the engine's request row must say `script_leg_<leg>=done` with
no `script_leg_miss`, unless another leg denied first. A row with `started_host`, or none, is a start.
Ends `script-legs: <N> cases, <M> unexplained, <P> starts`; exit 1 when M or P is not 0.
Under `--corpus --tree` a hosted leg has no host, so a diff on a payload its rule admits is recorded.
"""

from __future__ import annotations

import argparse
import atexit
import difflib
import functools
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatchcase
from pathlib import Path

_NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DOOR_OP = "hooks.dispatch_event"
_EXTRA_PRODUCTION_ONLY = {"Workflow": ("block-unharvested-canvas-dispatch.py",)}
_ENGINE_AGGREGATOR_RE = re.compile(r"^preuse-[a-z]+-dispatch\.py$")
_TIMEOUT_S = 120
CORPUS_DIR = Path(__file__).resolve().parent / "tests" / "fixtures" / "dispatch_event_parity" / "saved_corpus"
_HOME_TOKEN = "__HOME__"
_NO_DISPATCH_MARKER = "no origin worktree resolvable"
_CWD_TOKEN = "<CWD>"
_SID_TOKEN = "<SESSION>"
_SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
_OTHER_SESSION_ENV = (
    "COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID",
    "GROK_SESSION_ID", "VIBE_SESSION_ID", "MUSE_SESSION_ID", "COORDINATOR_AGENT_SESSION",
)
_AGENT_TOKEN = "<AGENT>"
_HEX_TOKEN = "<HEX>"
_PATH_TOKEN_RE = re.compile(r"[\w.\-<>]*[/\\][\w./\\\-<>]*")
_HEX_NAME_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{8,}(?![0-9A-Za-z])")
_REPO_ROOT = Path(__file__).resolve().parents[2]
_ENV_SET_REL = ("coordinator_core", "warm", "door", "door_env_set.h")
_PARENT_TRANSCRIPT_TOKEN = "/placeholder-parent-transcript.jsonl"
#: Past the 0.90 compaction band under any model or configured window; the parent stays far below it.
_NEAR_COMPACTION_TOKENS = 990000
_PARENT_TOKENS = 1000
_TREE_FAILED_MARKER = "tree dispatch failed"
_TREE_CHILD = f"""
import json, sys
sys.path.insert(0, sys.argv[1])
try:
    from coordinator_core._hook_envelope import render_stdout
    from coordinator_core.hooks.event_dispatch import dispatch_event
    from coordinator_core.ipc import allow_unstamped_dispatch
    # --tree names an unpublished checkout on purpose; SubagentStart dispatches through the stamp gate.
    allow_unstamped_dispatch()
    event = json.load(sys.stdin)
    sys.stdout.write(render_stdout(dispatch_event(event), event.get("hook_event_name")))
except Exception as exc:
    print("{_TREE_FAILED_MARKER}: " + repr(exc), file=sys.stderr)
"""


def _python() -> str:
    """A console python for a child process (lib/python_interp), never a forwarder exe."""
    import os

    lib_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib")
    if lib_dir not in sys.path:
        sys.path.append(lib_dir)
    from python_interp import resolve_console_python

    return resolve_console_python() or sys.executable


class Refusal(Exception):
    """A typed refusal: the check cannot run, and says which key is missing."""


def _claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))


def resolve_plugin_root(env=None) -> Path:
    """The coordinator plugin root: CLAUDE_PLUGIN_ROOT, else its installPath in installed_plugins.json,
    else the coordinator/ folder of the machine-local `repos.content_root`."""
    env = os.environ if env is None else env
    explicit = env.get("CLAUDE_PLUGIN_ROOT")
    if explicit:
        return Path(explicit)
    installed = _claude_dir() / "plugins" / "installed_plugins.json"
    try:
        plugins = json.loads(installed.read_text(encoding="utf-8")).get("plugins", {})
    except (OSError, ValueError):
        plugins = {}
    for key, entries in plugins.items():
        if key.split("@", 1)[0] != "coordinator":
            continue
        for entry in entries if isinstance(entries, list) else [entries]:
            path = entry.get("installPath") if isinstance(entry, dict) else None
            if path:
                return Path(path)
    doe = _registry_content_root()
    if doe:
        return Path(doe) / "coordinator"
    raise Refusal(
        "refused: CLAUDE_PLUGIN_ROOT unset and no coordinator installPath in installed_plugins.json"
        " and no repos.content_root in the machine-local registry")


def _registry_content_root() -> str | None:
    """`repos.content_root` from the settings home's registry.local.toml, then registry.toml."""
    for name in ("registry.local.toml", "registry.toml"):
        try:
            import tomllib

            data = tomllib.loads((settings_home() / "machine-local" / name).read_text(encoding="utf-8"))
        except (ImportError, OSError, ValueError):
            continue
        table = data.get("repos")
        for value in (table.get("content_root") if isinstance(table, dict) else None, data.get("repos.content_root")):
            if isinstance(value, str) and value:
                return value
    return None


_LEDGER_REL = ("coordinator_core", "hooks", "production_leg_ledger.py")


def _ledger_module() -> object:
    """The ledger file (stdlib-only leaf) loaded without importing the engine package."""
    path = Path(__file__).resolve().parents[2].joinpath(*_LEDGER_REL)
    if not path.is_file():
        raise Refusal(f"refused: PRODUCTION_LEG_LEDGER not found at {path}")
    name = "_production_leg_ledger_under_check"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_ledger() -> dict:
    """PRODUCTION_LEG_LEDGER, loaded from its file."""
    return dict(_ledger_module().PRODUCTION_LEG_LEDGER)


def load_recorded_divergences() -> tuple:
    """RECORDED_DIVERGENCES, loaded from the ledger file."""
    return tuple(_ledger_module().RECORDED_DIVERGENCES)


#: Legs whose ledger key names a repo the published mirror renames, as a glob both names match.
_RENAMED_LEG_GLOBS = ("*_abort_banner", "*-?*-detect")


def _ledger_entry(ledger: dict, leg: str) -> object | None:
    """The ledger entry of `leg`, by name or through the one glob both names match.

    trap: the published mirror renames a repo-named ledger key while the plugin keeps its script's name.
    """
    if leg in ledger:
        return ledger[leg]
    for glob in _RENAMED_LEG_GLOBS:
        if fnmatchcase(leg, glob):
            return next((entry for name, entry in ledger.items() if fnmatchcase(name, glob)), None)
    return None


def _leg_key(script: str) -> str:
    return script[:-3] if script.endswith(".py") else script


def production_only_legs(plugin_root: Path, event: str, subject: str, ledger: dict | None = None,
                         tree: bool = False) -> list[str]:
    """Manifest script legs matching `subject` with no native op in the ledger; aggregators are not listed.

    `subject` is what the harness matches the event on (see `matcher_subject`).
    A leg the ledger maps to a native op is dropped, and so is one with a `hosted_op` unless `tree`
    (no host runs it there); a leg with only a reason, or no entry, stays listed.
    """
    legs = _manifest_legs(plugin_root, event, subject)
    if ledger is None:
        return legs
    def dropped(entry: object) -> bool:
        return bool(getattr(entry, "native_op", None) or (getattr(entry, "hosted_op", None) and not tree))

    return [leg for leg in legs if not dropped(_ledger_entry(ledger, _leg_key(leg)))]


def leg_descriptions(legs: list[str], ledger: dict) -> tuple[list[str], list[str]]:
    """(`leg (reason)` strings, legs with no ledger reason) for the header."""
    shown: list[str] = []
    missing: list[str] = []
    for leg in legs:
        entry = _ledger_entry(ledger, _leg_key(leg))
        if entry is None or not entry.reason:
            missing.append(leg)
        else:
            shown.append(f"{leg} ({entry.reason})")
    return shown, missing


def matcher_subject(event: str, payload: dict) -> str:
    """The payload field a manifest matcher is tested against: `source` for SessionStart, else `tool_name`."""
    return payload.get("source" if event == "SessionStart" else "tool_name") or ""


def _registered_events(plugin_root: Path) -> dict[str, set[str]]:
    """Leg name to the events the plugin manifest registers its script on."""
    manifest = json.loads((plugin_root / "hooks" / "dispatch-manifest.json").read_text(encoding="utf-8"))
    events: dict[str, set[str]] = {}
    for event, entries in manifest.items():
        for entry in entries if isinstance(entries, list) else []:
            for key in ("script", "then_script"):
                if entry.get(key):
                    events.setdefault(_leg_key(entry[key]), set()).add(event)
    return events


def _manifest_legs(plugin_root: Path, event: str, subject: str) -> list[str]:
    """Script legs of the plugin manifest matching the subject; the engine aggregators are not listed."""
    manifest = json.loads((plugin_root / "hooks" / "dispatch-manifest.json").read_text(encoding="utf-8"))
    legs: list[str] = []
    for entry in manifest.get(event, []):
        matcher = entry.get("matcher")
        if matcher not in (None, "", "*") and re.fullmatch(matcher, subject) is None:
            continue
        for key in ("script", "then_script"):
            name = entry.get(key)
            if name and not _ENGINE_AGGREGATOR_RE.match(name) and name not in legs:
                legs.append(name)
    for name in _EXTRA_PRODUCTION_ONLY.get(subject, ()):
        if name not in legs:
            legs.append(name)
    return legs


def settings_home() -> Path:
    return Path(
        os.environ.get("COORDINATOR_SETTINGS_HOME")
        or Path(os.environ.get("CLAUDE_HOME") or Path.home()) / ".agent-coordinator-settings"
    )


def hook_run_argv() -> list[str]:
    bin_dir = settings_home() / "bin"
    for name in ("hook-run.exe", "hook-run.cmd", "hook-run"):
        if (bin_dir / name).exists():
            return [str(bin_dir / name), "--stdin-hook", _DOOR_OP]
    raise Refusal(f"refused: hook-run not found under {bin_dir} (COORDINATOR_SETTINGS_HOME)")


def _scratch_parent() -> Path:
    lib = str(Path(__file__).resolve().parent / "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    import cc_invoke  # noqa: PLC0415

    cc_invoke.ensure_engine_on_path(__file__)
    from coordinator_core.temp_layout import managed_tempdir  # noqa: PLC0415

    return managed_tempdir()


def make_fixture_parent(prefix: str) -> Path:
    """A fresh folder under the throwaway folder, to hold a fixture git repo."""
    _scratch_parent()  # bootstraps the engine onto sys.path
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone  # noqa: PLC0415

    return mkdtemp_for_clone(_REPO_ROOT, prefix=prefix).resolve()


def make_foreign_cwd() -> Path:
    """A fresh temp dir with no `.git` in it or any ancestor."""
    tmp = Path(tempfile.mkdtemp(prefix="dispatch-parity-", dir=_scratch_parent())).resolve()
    for parent in (tmp, *tmp.parents):
        if (parent / ".git").exists():
            shutil.rmtree(tmp, ignore_errors=True)
            raise Refusal(f"refused: temp root {tmp.parent} sits inside a git tree")
    return tmp


def _run(argv: list[str], payload: str, cwd: Path, env: dict | None = None) -> tuple[str, str]:
    extra = {} if env is None else {"env": env}
    done = subprocess.run(
        argv, input=payload, capture_output=True, text=True, cwd=str(cwd), timeout=_TIMEOUT_S,
        creationflags=_NO_CONSOLE, **extra,
    )
    return done.stdout or "", done.stderr or ""


def _mask(text: str, cwd: Path, session_id: str) -> str:
    """`text` with the side's cwd (plain, posix and JSON-escaped), session id and the generated hex
    names inside file paths replaced by fixed tokens."""
    for raw in (str(cwd), json.dumps(str(cwd))[1:-1], cwd.as_posix()):
        text = text.replace(raw, _CWD_TOKEN)
    text = text.replace(session_id, _SID_TOKEN)
    return _PATH_TOKEN_RE.sub(lambda m: _HEX_NAME_RE.sub(_HEX_TOKEN, m.group(0)), text)


def _expand_home(value: object) -> object:
    """`value` with `__HOME__` in every string replaced by the running home directory."""
    if isinstance(value, str):
        return value.replace(_HOME_TOKEN, str(Path.home()))
    if isinstance(value, list):
        return [_expand_home(item) for item in value]
    if isinstance(value, dict):
        return {key: _expand_home(item) for key, item in value.items()}
    return value


def _session_id(side: str) -> str:
    """A fresh session id; `side` is four characters so both sides' ids have one length."""
    return f"parity-{side}-{uuid.uuid4().hex[:16]}"


def _write_usage(path: Path, tokens: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"type": "assistant", "message": {"model": "claude-parity", "usage": {
        "input_tokens": 1, "cache_read_input_tokens": tokens - 1}}}
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")


def side_payload(payload: dict, cwd: Path, session_id: str) -> dict:
    """The payload one side is sent: `payload` with that side's cwd and session id.

    A payload with an `agent_id` and the parent-transcript placeholder also gets, under `cwd`, a small
    parent transcript and the subagent's own near-compaction one, plus an agent id of this side's own
    (same length on both sides), so the warn-once marker of one side never silences the other.
    """
    sent = {**payload, "cwd": str(cwd), "session_id": session_id}
    if payload.get("agent_id") and payload.get("transcript_path") == _PARENT_TRANSCRIPT_TOKEN:
        agent_id = "a" + session_id.rsplit("-", 1)[-1]
        parent = cwd / "parent.jsonl"
        _write_usage(parent, _PARENT_TOKENS)
        _write_usage(parent.with_suffix("") / "subagents" / f"agent-{agent_id}.jsonl", _NEAR_COMPACTION_TOKENS)
        sent.update(agent_id=agent_id, transcript_path=str(parent))
    return sent


_MINTED_TAIL_RE = re.compile(r'^((?:plan_id|deliverable_id): *"?(?:pln|dlv)-[a-z0-9-]*-)[0-9a-f]{6}("?)$', re.MULTILINE)
_FRONTMATTER_RE = re.compile(r"\A---\n.*?\n---$", re.MULTILINE | re.DOTALL)
_UNCOMPARED_DIRS = (".git", ".coordinator-local")
_GIT_CWD_NAME = "parity-repo"
_PARITY_KEY = "_parity"
_DISPATCHED_NAME = "dispatched-agents.txt"


def split_parity(payload: dict) -> tuple[dict, dict]:
    """(the payload that may be sent, the fixture's `_parity` settings)."""
    sent = dict(payload)
    parity = sent.pop(_PARITY_KEY, None) or {}
    agent_id = sent.get("agent_id")
    if parity.get("dispatched_type") and agent_id and not re.fullmatch(r"[A-Za-z0-9_-]+", str(agent_id)):
        raise Refusal(f"refused: agent_id {agent_id!r} is not a plain directory name")
    return sent, parity


@functools.cache
def _template(build) -> Path:
    """A folder that `build(folder)` fills once per run of this tool; the repos of the cases are copies of it."""
    folder = make_foreign_cwd()
    atexit.register(_remove_tree, folder)
    build(folder)
    return folder


def _copy_template(build, cwd: Path) -> None:
    shutil.copytree(_template(build), cwd, dirs_exist_ok=True)


def _build_plans_repo(repo: Path) -> None:
    """A repo on branch main with docs/plans/, a docs/README.md Plans heading and one commit."""
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / "docs" / "README.md").write_text("# Docs\n\n## Plans\n", encoding="utf-8")
    _git(["init", "-q", "-b", "main"], repo)
    _git(["add", "docs/README.md"], repo)
    _git(["commit", "-qm", "init"], repo)


def _build_plain_repo(repo: Path) -> None:
    (repo / "tracked.txt").write_text("a\n", encoding="utf-8")
    _git(["init", "-q"], repo)
    _git(["add", "tracked.txt"], repo)
    _git(["commit", "-qm", "init"], repo)


def _build_split_repo(repo: Path) -> None:
    """The plain repo and, committed, a split directory `docs/` whose README is stale."""
    _copy_template(_build_plain_repo, repo)
    (repo / "docs").mkdir()
    for name, text in _SPLIT_FILES.items():
        (repo / "docs" / name).write_text(text, encoding="utf-8", newline="\n")
    _git(["add", "docs"], repo)
    _git(["commit", "-qm", "split"], repo)


def _setup_cwd(cwd: Path, parity: dict, agent_id: object, session_id: str) -> None:
    """Builds what the fixture's `_parity` `git` and `dispatched_type` ask for in one side's cwd."""
    if parity.get("git"):
        _copy_template(_build_plain_repo, cwd)
    agent_type = parity.get("dispatched_type")
    if agent_type and agent_id:
        hub = cwd / ".coordinator-local" / "coordinator-sessions"
        (hub / ".agents" / str(agent_id)).mkdir(parents=True)
        (hub / ".agents" / str(agent_id) / "em-session-id.txt").write_text(session_id + "\n", encoding="utf-8")
        (hub / session_id).mkdir(parents=True)
        (hub / session_id / _DISPATCHED_NAME).write_text(
            f"{agent_id}\tunknown\t{agent_type}\t1\n", encoding="utf-8")


def _mask_minted_tails(text: str) -> str:
    """`text` with the random tail of the frontmatter plan_id and deliverable_id lines masked."""
    block = _FRONTMATTER_RE.match(text)
    if block is None:
        return text
    return _MINTED_TAIL_RE.sub(r"\g<1><TAIL>\g<2>", block.group(0)) + text[block.end():]


def _side_files(repo: Path, mask, contents: bool) -> dict:
    """The files a side left in its repo, outside .git.

    With `contents`: {relative path: masked content}, .coordinator-local left out. Without: {masked
    path: masked path} of every file, a dispatched-agents.txt adding its rows' first three columns.
    """
    files = {}
    for path in sorted(repo.rglob("*")):
        rel = path.relative_to(repo)
        if rel.parts[0] in (_UNCOMPARED_DIRS if contents else (".git",)) or not path.is_file():
            continue
        if contents:
            text = path.read_bytes().decode("utf-8", errors="backslashreplace").replace("\r\n", "\n")
            files[rel.as_posix()] = _mask_minted_tails(mask(text))
            continue
        name = mask("./" + rel.as_posix())
        lines = [name]
        if path.name == _DISPATCHED_NAME:
            lines += [mask(" | ".join(row.split("\t")[:3]))
                      for row in path.read_text(encoding="utf-8").splitlines()]
        files[name] = "\n".join(lines)
    return files


def _body(sent: dict, cut_after: str | None) -> str:
    body = json.dumps(sent)
    if cut_after is None:
        return body
    at = body.find(cut_after)
    if not cut_after or at < 0:
        raise Refusal(f"refused: _parity.cut_after {cut_after!r} is not in the payload body")
    return body[: at + len(cut_after)]


def _side_env(session_id: str, git_cwd: bool) -> dict:
    """The environment of one side: as in a harness, it names the session the payload names.

    trap: a session name inherited from the caller reaches one side's `author:` stamp and not the other's.
    """
    dropped = (*_OTHER_SESSION_ENV, "CLAUDE_PROJECT_DIR") if git_cwd else _OTHER_SESSION_ENV
    env = {key: value for key, value in os.environ.items() if key not in dropped}
    env[_SESSION_ENV] = session_id
    return env


def _run_side(argv: list[str], payload: dict, side: str, parity: dict | None = None, env: dict | None = None, *,
              tree: bool = False, session_env: str | None = None, before=None,
              after=None, plugin_root: Path | None = None,
              beside: list[str] | None = None) -> tuple[object, str, dict]:
    """(normalised masked stdout, stderr, files) of one side run with its own cwd and session id.

    `parity` adds to the payload's own `_parity`. `env` None builds the harness environment
    (`_side_env`), naming `plugin_root` as CLAUDE_PLUGIN_ROOT when given. `files` is filled only for a `_parity` `cwd: "git"` (contents) or `git` (names).
    `tree` puts the side's door-forwarded env in the payload, as the door does. `session_env` names a
    variable set to the session id, then a UUID: the engine records no other shape. `before(cwd)` runs
    on the built cwd and `after(cwd, session_id)` once the call returned, both while the cwd exists.
    `beside` is a second program that gets the same input in the same cwd at the same time, and once more when both
    have ended; `after` is then called a second time. Its answers are not read.
    """
    payload, control = split_parity(payload)
    control = {**control, **(parity or {})}
    git_cwd = control.get("cwd") == "git"
    tmp = make_fixture_parent("dispatch-parity-") if git_cwd else make_foreign_cwd()
    # trap: the scaffolder writes the repo's folder name into a plan, so both sides' repos share one.
    cwd = tmp / _GIT_CWD_NAME if git_cwd else tmp
    session_id = str(uuid.uuid4()) if session_env else _session_id(side)
    files: dict = {}
    try:
        if git_cwd:
            _copy_template(_build_plans_repo, cwd)
        if env is None:
            env = _side_env(session_id, git_cwd)
            if plugin_root:
                env["CLAUDE_PLUGIN_ROOT"] = str(plugin_root)
        sent = side_payload(_fill_cwd(payload, cwd), cwd, session_id)
        if session_env:
            env = {**env, session_env: session_id}
        if control.get("omit_session"):
            del sent["session_id"]
        if tree:
            sent["env"] = {**forwarded_env(env), **sent.get("env", {})}

        def mask(text: str) -> str:
            text = _mask(text, cwd, session_id)
            if sent.get("agent_id") != payload.get("agent_id"):
                text = text.replace(sent["agent_id"], _AGENT_TOKEN)
            return text

        _setup_cwd(cwd, control, sent.get("agent_id"), session_id)
        if before:
            before(cwd)
        body = _body(sent, control.get("cut_after"))
        with ThreadPoolExecutor(1) as pool:
            other = pool.submit(_run, beside, body, cwd, env) if beside else None
            stdout, stderr = _run(argv, body, cwd, env)
            if other:
                other.result()
        if after:
            after(cwd, session_id)
        if beside:
            _run(beside, body, cwd, env)
            if after:
                after(cwd, session_id)
        if git_cwd or control.get("git"):
            files = _side_files(cwd, mask, contents=git_cwd)
    finally:
        _remove_tree(tmp)
    return normalise(mask(stdout)), stderr, files


def forwarded_env(env=None) -> dict:
    """The caller's env reduced to the names and prefixes the native door forwards (door_env_set.h)."""
    env = os.environ if env is None else env
    header = _REPO_ROOT.joinpath(*_ENV_SET_REL)
    if not header.is_file():
        raise Refusal(f"refused: door env set not found at {header}")
    names_block, _, prefix_block = header.read_text(encoding="utf-8").partition("#define DOOR_ENV_PREFIXES")
    names = set(re.findall(r"^\s*X\((\w+)\)", names_block, re.MULTILINE))
    prefixes = tuple(re.findall(r"^\s*X\((\w+)\)", prefix_block, re.MULTILINE))
    return {k: v for k, v in env.items() if v and (k in names or (prefixes and k.startswith(prefixes)))}


def tree_argv() -> list[str]:
    """The native side under `--tree`: this checkout's `dispatch_event` in a child interpreter."""
    return [_python(), "-c", _TREE_CHILD, str(_REPO_ROOT)]


def _without_deny(production: object) -> object:
    """`production` with the hook deny (decision and reason) removed; `{}` when nothing else is left."""
    if not isinstance(production, dict) or not isinstance(production.get("hookSpecificOutput"), dict):
        return production
    kept = {k: v for k, v in production["hookSpecificOutput"].items()
            if k not in ("permissionDecision", "permissionDecisionReason")}
    if set(kept) <= {"hookEventName"}:
        return {}
    return {**production, "hookSpecificOutput": kept}


def recorded_divergence(
    divergences: tuple, event: str, tool_name: str, production: object, native: object, which=shutil.which,
) -> object | None:
    """The RECORDED_DIVERGENCES row that explains this diff, or None.

    A row explains it only when the production answer holds its marker and the native answer is the
    expected one: it holds `native_marker`, or is `{}` when `native_marker` is None. Where the row's
    `rewrite_needs` executable is not on PATH (`which` returns None) the door skips its rewrite, and the
    production answer minus its deny is the expected native answer instead.

    Two exact forms match the whole native answer: `native_only` (native is that context alone;
    production holds `marker`, or is `{}` when `marker` is "") and `rewrites` (production with the
    pairs applied to its strings equals the native answer).
    """
    production_text = json.dumps(production, ensure_ascii=False)
    native_text = json.dumps(native, ensure_ascii=False)
    for row in divergences:
        if row.event != event or re.fullmatch(row.tool_regex, tool_name) is None:
            continue
        if row.native_only is not None:
            expected = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": row.native_only}}
            production_matches = row.marker in production_text if row.marker else production == {}
            if production_matches and native == expected:
                return row
            continue
        if row.rewrites:
            if row.marker in production_text and _rewritten(production, row.rewrites) == native:
                return row
            continue
        if row.marker not in production_text:
            continue
        if row.native_marker is None and native == {}:
            return row
        if row.native_marker is not None and row.native_marker in native_text:
            return row
        if row.rewrite_needs is not None and which(row.rewrite_needs) is None and native == _without_deny(production):
            return row
    return None


def _rewritten(value: object, rewrites: tuple) -> object:
    """`value` with every (regex, replacement) pair applied, in order, to each string in it."""
    if isinstance(value, str):
        for pattern, replacement in rewrites:
            value = re.sub(pattern, replacement, value)
        return value
    if isinstance(value, list):
        return [_rewritten(item, rewrites) for item in value]
    if isinstance(value, dict):
        return {key: _rewritten(item, rewrites) for key, item in value.items()}
    return value


def normalise(stdout: str) -> object:
    """Parsed JSON of a stdout; empty is `{}`; unparseable text is kept as a string."""
    text = (stdout or "").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError:
        return text


def render(value: object) -> list[str]:
    return json.dumps(value, indent=2, sort_keys=True).splitlines()


def evaluate(event: str, payload: dict, plugin_root: Path, tree: bool = False) -> tuple[str, str, str]:
    """(kind, report, summary) for one payload; kind is `equal`, `recorded` or `unexplained`.

    `summary` is the one-line verdict the corpus mode prints: `equal`, `recorded: <leg>: <reason>`
    or the first line of the failure.
    """
    payload, parity = split_parity(_expand_home(payload))
    tool_name = payload.get("tool_name") or ""
    ledger = load_ledger()
    legs = production_only_legs(plugin_root, event, matcher_subject(event, payload), ledger, tree)
    shown, missing = leg_descriptions(legs, ledger)
    header = f"event={event} tool={tool_name} plugin_root={plugin_root}\nPRODUCTION_ONLY_LEGS: {', '.join(shown) or '(none)'}"
    if missing:
        line = f"no ledger reason for production-only leg(s): {', '.join(missing)}"
        return "unexplained", f"{header}\n{line}", line
    hook_run = None if tree else hook_run_argv()
    production, _, production_files = _run_side(
        [_python(), str(plugin_root / "hooks" / "scripts" / "hook-dispatch.py"), event], payload, "prod",
        parity, plugin_root=plugin_root)
    native, native_err, native_files = _run_side(
        tree_argv() if tree else hook_run, payload, "nati", parity, tree=tree, plugin_root=plugin_root)
    if _NO_DISPATCH_MARKER in native_err or (tree and _TREE_FAILED_MARKER in native_err):
        line = f"native did not dispatch: {native_err.strip().splitlines()[-1]}"
        return "unexplained", f"{header}\n{line}", line
    hostless = _hostless_leg(payload, event) if tree else None
    hostless_line = f"recorded: {hostless}: no host under --tree"
    if production_files != native_files:
        if hostless:
            return "recorded", f"{header}\n{hostless_line}", hostless_line
        names = sorted(
            name for name in {*production_files, *native_files}
            if production_files.get(name) != native_files.get(name))
        line = f"files differ: {', '.join(names)}"
        diffs = [
            "\n".join(difflib.unified_diff(
                production_files.get(name, "").splitlines(), native_files.get(name, "").splitlines(),
                fromfile=f"production {name}", tofile=f"native {name}", lineterm=""))
            for name in names]
        return "unexplained", "\n".join([header, line, *diffs]), line
    if production == native:
        return "equal", f"{header}\nparity: equal", "equal"
    row = recorded_divergence(load_recorded_divergences(), event, tool_name, production, native)
    if row is not None:
        line = f"recorded: {row.leg}: {row.reason}"
        return "recorded", f"{header}\n{line}", line
    if hostless:
        return "recorded", f"{header}\n{hostless_line}", hostless_line
    native_name = f"{'tree' if tree else 'hook-run'} {_DOOR_OP}"
    diff = "\n".join(difflib.unified_diff(
        render(production), render(native), fromfile="production hook-dispatch.py",
        tofile=native_name, lineterm=""))
    return "unexplained", f"{header}\n{diff}", "unexplained diff"


def check(event: str, fixture: Path, plugin_root: Path) -> tuple[bool, str]:
    """(passed, report) for one fixture; an equal or recorded verdict passes."""
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    kind, report, _ = evaluate(event, payload, plugin_root)
    return kind != "unexplained", report


def check_corpus(plugin_root: Path, corpus_dir: Path | None = None, tree: bool = False,
                 only_event: str | None = None) -> tuple[int, str]:
    """(unexplained count, report) over every payload in the saved corpus, or those of `only_event`."""
    corpus_dir = CORPUS_DIR if corpus_dir is None else corpus_dir
    files = sorted(corpus_dir.glob("*.json"))
    if only_event:
        files = [p for p in files
                 if json.loads(p.read_text(encoding="utf-8")).get("hook_event_name") == only_event]
    if not files:
        raise Refusal(f"refused: no saved payloads under {corpus_dir}"
                      + (f" for event {only_event}" if only_event else ""))
    lines: list[str] = []
    unexplained = 0
    for path in files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        event = payload.get("hook_event_name")
        if not event:
            unexplained += 1
            lines.append(f"{path.name}: unexplained: payload carries no hook_event_name")
            continue
        kind, report, summary = evaluate(event, payload, plugin_root, tree)
        lines.append(f"{path.name}: {summary}")
        if kind == "unexplained":
            unexplained += 1
            lines.extend(f"    {row}" for row in report.splitlines())
    lines.append(f"corpus: {len(files)} payloads, {unexplained} unexplained")
    return unexplained, "\n".join(lines)


CASES_PATH = Path(__file__).resolve().parent / "tests" / "fixtures" / "dispatch_event_parity" / "applicability_cases.json"
_LABEL_ONLY_LEGS = ("postuse-sendmessage-unimatrix-route",)
_RECORDER = "import sys\nsys.stdin.read()\nopen(sys.argv[1], 'w').close()\n"
_ALLOWED_CHANGES = {
    leg: {".coordinator-local/hook-friction.jsonl"}
    for leg in ("pretooluse-config-abs-path-guard", "preuse-write-dispatch")
}
_CWD_PLACEHOLDER = "__CWD__"
_APPLICABILITY_SESSION = "s1"


def _git(args: list[str], cwd: Path) -> None:
    subprocess.run(
        ["git", "-c", "user.name=parity", "-c", "user.email=parity@example.invalid", *args],
        cwd=str(cwd), capture_output=True, check=True, timeout=_TIMEOUT_S, creationflags=_NO_CONSOLE,
    )


def _arm(work: Path, plugin_root: Path) -> tuple[Path, dict]:
    """(temp git repo, env) in which every real script can answer: the Perforce submit fence on, no
    EM-role variables, probe hubs inside the temp dir."""
    repo = work / "repo"
    repo.mkdir(parents=True)
    _build_plain_repo(repo)
    home = work / "home"
    (home / "machine-local").mkdir(parents=True)
    (home / "machine-local" / "registry.toml").write_text("[policy]\np4_no_submit = true\n", encoding="utf-8")
    (repo / ".em-probe-hubs").mkdir()
    env = {k: v for k, v in os.environ.items() if k not in ("COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER")}
    env.update(
        COORDINATOR_EM_PROBE_HUBS_DIR=str(repo / ".em-probe-hubs"), COORDINATOR_SETTINGS_HOME=str(home),
        CLAUDE_PLUGIN_ROOT=str(plugin_root),
    )
    return repo, env


def _snapshot(repo: Path) -> dict:
    seen = {}
    for path in repo.rglob("*"):
        rel = path.relative_to(repo)
        if rel.parts[0] == ".git" or not path.is_file():
            continue
        info = path.stat()
        seen[rel.as_posix()] = (info.st_size, info.st_mtime_ns)
    return seen


def _fill_cwd(value: object, repo: Path) -> object:
    if isinstance(value, str):
        return value.replace(_CWD_PLACEHOLDER, str(repo))
    if isinstance(value, list):
        return [_fill_cwd(item, repo) for item in value]
    if isinstance(value, dict):
        return {key: _fill_cwd(item, repo) for key, item in value.items()}
    return value


def _prepare(repo: Path, setup: dict) -> None:
    """Resets the per-case file state, then builds `split_dir`."""
    for name in (".coordinator-local", "docs"):
        shutil.rmtree(repo / name, ignore_errors=True)
    if "split_dir" in setup:
        (repo / "docs").mkdir(parents=True)
        for name in setup["split_dir"]:
            (repo / "docs" / name).write_text("", encoding="utf-8")


def _applicability_cases(corpus_dir: Path, cases_path: Path) -> tuple[list[dict], list[Path]]:
    rows = json.loads(cases_path.read_text(encoding="utf-8")) if cases_path.is_file() else []
    cases = [dict(row, name=f"{row['leg']} {row.get('why', 'case')}") for row in rows]
    files = sorted(corpus_dir.glob("*.json"))
    if not files and not cases:
        raise Refusal(f"refused: no saved payloads under {corpus_dir} and no cases in {cases_path}")
    return cases, files


def _remove_tree(root: Path) -> None:
    """Removes `root`; git's read-only object files would otherwise stay behind on Windows."""
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            path.chmod(stat.S_IREAD | stat.S_IWRITE)
    shutil.rmtree(root, ignore_errors=True)


def check_applicability(plugin_root: Path, corpus_dir: Path | None = None, cases_path: Path | None = None) -> tuple[int, str]:
    """(wrong count, report): the filter against the real scripts, per the module docstring."""
    corpus_dir = CORPUS_DIR if corpus_dir is None else corpus_dir
    cases_path = CASES_PATH if cases_path is None else cases_path
    legs = sorted(leg for leg, entry in load_ledger().items() if entry.reason)
    hook_run = hook_run_argv()[:2]
    rows, files = _applicability_cases(corpus_dir, cases_path)
    work = make_fixture_parent("dispatch-applicability-")
    lines: list[str] = []
    checks = skipped = wrong = 0
    try:
        repo, env = _arm(work, plugin_root)
        recorder, marker = work / "recorder.py", work / "marker"
        recorder.write_text(_RECORDER, encoding="utf-8")

        def filter_runs(leg: str, body: str) -> bool:
            marker.unlink(missing_ok=True)
            _run([*hook_run, f"--when-applies={leg}", "--", sys.executable, str(recorder), str(marker)], body, repo, env)
            return marker.exists()

        if not filter_runs("no-such-leg", "{}"):
            raise Refusal(f"refused: {hook_run[0]} does not know --when-applies (an unknown leg must start the command)")
        work_items = [(row["leg"], row["name"], row["payload"], row.get("expect"), row.get("setup", {}),
                       bool(row.get("control")), None) for row in rows]
        registered = _registered_events(plugin_root) if files else {}
        rule_events = {rule.leg: rule.events.split("|") for rule in _ledger_module().PRODUCTION_LEG_RULES}
        for path in files:
            payload, _ = split_parity(json.loads(path.read_text(encoding="utf-8")))
            event = payload.get("hook_event_name")
            work_items.extend((leg, path.name, payload, None, {}, False, event) for leg in legs)
        for leg, name, payload, expect, setup, control, saved_event in work_items:
            _prepare(repo, setup)
            body = json.dumps(_fill_cwd(_expand_home({
                "cwd": str(repo), "session_id": _APPLICABILITY_SESSION, **payload}), repo))
            script = plugin_root / "hooks" / "scripts" / f"{leg}.py"
            real = leg not in _LABEL_ONLY_LEGS and script.is_file()
            checks += 1
            ran = filter_runs(leg, body)
            if not ran:
                skipped += 1
            if expect == "run" and not ran:
                wrong += 1
                lines.append(f"wrong: {leg}: {name}: labelled run but the filter skipped it")
            elif expect == "skip" and ran:
                wrong += 1
                lines.append(f"wrong: {leg}: {name}: labelled skip but the filter started it")
            unregistered = saved_event is not None and saved_event not in registered.get(leg, {saved_event})
            unruled = not control and leg in rule_events and payload.get("hook_event_name") not in rule_events[leg]
            if not real or unregistered or unruled or not (control or not ran):
                continue
            before = _snapshot(repo)
            stdout, _ = _run([_python(), str(script)], body, repo, env)
            changed = {rel for rel, seen in _snapshot(repo).items() if before.get(rel) != seen}
            if control:
                if not stdout.strip() and not changed:
                    wrong += 1
                    lines.append(f"wrong: {leg}: {name}: control stayed silent")
                continue
            changed -= _ALLOWED_CHANGES.get(leg, set())
            if stdout.strip() or changed:
                wrong += 1
                what = "printed" if stdout.strip() else f"changed {sorted(changed)}"
                lines.append(f"wrong: {leg}: {name}: filter skipped but the script {what}")
    finally:
        _remove_tree(work)
    lines.append(f"applicability: {checks} checks, {skipped} skipped, {wrong} wrong")
    return wrong, "\n".join(lines)


SCRIPT_CASES_PATH = Path(__file__).resolve().parent / "tests" / "fixtures" / "dispatch_event_parity" / "script_leg_cases.json"
_SESSION_VAR = "COORDINATOR_SESSION_ID"
_ROW_LOG_REL = (".coordinator-local", "coordinator-sessions", "logs", "op-latency.jsonl")
_ROW_WAIT_S = 3.0
_CAP_RE = re.compile(r"(?:\$env:)?\b[A-Z_]+_THREADS=(?:'\d+'|\d+)")
_SPLIT_FILES = {
    "_preamble.md": "# Parity split\n\nPreamble.\n",
    "alpha.md": "## Alpha\n\nFirst body.\n",
    "README.md": "stale\n",
}
_WARMUP = (
    {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "python x.py"}},
    {"hook_event_name": "PostToolUse", "tool_name": "Write", "tool_input": {"file_path": "__CWD__/docs/a.md"}},
)


def _plugin_script_legs() -> object:
    """This checkout's `plugin_script_legs`, imported only by the modes that need its leg table."""
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    from coordinator_core.hooks import plugin_script_legs

    return plugin_script_legs


def _leg_names() -> tuple:
    return tuple(leg for leg, _, _ in _plugin_script_legs().SCRIPT_LEGS.values())


def _hostless_leg(payload: dict, event: str) -> str | None:
    """The first hosted leg whose rule admits `payload`, or None. The manifest listing is not
    consulted: it leaves out the hosted write dispatcher as an engine aggregator."""
    for leg in _leg_names():
        if _plugin_script_legs().could_act(leg, {"hook_event_name": event, **payload}):
            return leg
    return None


def _request_row(cwd: Path, session_id: str) -> dict | None:
    """The engine's handler row for `session_id` under `cwd`, waiting up to `_ROW_WAIT_S` for it."""
    log = cwd.joinpath(*_ROW_LOG_REL)
    end = time.monotonic() + _ROW_WAIT_S
    while True:
        try:
            lines = log.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for line in reversed(lines):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if (row.get("kind"), row.get("op"), row.get("measurement_scope"), row.get("sid")) == (
                    "process_time", _DOOR_OP, "per_op_handler", session_id):
                return row
        if time.monotonic() >= end:
            return None
        time.sleep(0.1)


def _specific(answer: object) -> dict:
    hso = answer.get("hookSpecificOutput") if isinstance(answer, dict) else None
    return hso if isinstance(hso, dict) else {}


def _denial(answer: object) -> str | None:
    hso = _specific(answer)
    if hso.get("permissionDecision") == "deny":
        return str(hso.get("permissionDecisionReason") or "")
    if isinstance(answer, dict) and answer.get("decision") == "block":
        return str(answer.get("reason") or "")
    return None


def _command_of(answer: object) -> str:
    updated = _specific(answer).get("updatedInput")
    return str(updated.get("command") or "") if isinstance(updated, dict) else ""


#: Legs whose refusal the engine passes on as advice -> the words of the reason it leaves out.
_ADVICE_LEGS = {"guard-python-syntax-on-write": ", so it cannot land"}


def judge_script_leg(leg: str, case: dict, script: object, engine: object, row: dict | None) -> tuple[str | None, str]:
    """(why the case is unexplained or None, how it was answered).

    The second part is `deny`, `context`, `rewrite` or `silent` for the script's own answer, or
    `denied first by <reason head>` when another leg's deny ended the chain.
    """
    field = f"script_leg_{leg.replace('-', '_')}"
    ran = bool(row) and row.get(field) == "done"
    script_deny, engine_deny = _denial(script), _denial(engine)
    context = _specific(script).get("additionalContext")
    original = str((case["payload"].get("tool_input") or {}).get("command") or "")
    command = _command_of(script)
    kind = "deny" if script_deny is not None else "rewrite" if command else "context" if context else "silent"
    expect = case.get("expect")
    if expect and expect != kind:
        return f"the script answered {kind}, the case expects {expect}: {json.dumps(script)[:200]}", kind
    if kind == "silent" and script != {}:
        return f"the script printed an answer that is no deny, context or rewrite: {json.dumps(script)[:200]}", kind
    forbidden = case.get("engine_must_not")
    if forbidden and forbidden in json.dumps(engine):
        return f"the engine answer holds {forbidden}", kind
    if engine_deny is not None and (script_deny is None or script_deny not in engine_deny) and not ran:
        return None, "denied first by " + (engine_deny.strip().splitlines() or ["(no reason)"])[0][:100]
    advised = kind == "deny" and leg in _ADVICE_LEGS
    if advised:
        if engine_deny is not None and script_deny in engine_deny:
            return f"the engine refuses what is advice: {script_deny[:200]!r}", kind
        context = script_deny.replace(_ADVICE_LEGS[leg], "")
    elif kind == "deny" and (engine_deny is None or script_deny not in engine_deny):
        return f"deny reason differs or is missing: {script_deny[:200]!r} vs {str(engine_deny)[:200]!r}", kind
    if engine_deny is None:
        if context and str(context) not in str(_specific(engine).get("additionalContext") or ""):
            return f"context differs or is missing: {str(context)[:200]!r}", kind
        if kind == "rewrite":
            # The plugin's row drops the script's rewrite (`--no-rewrite`); the engine's own cap op may add its caps.
            caps = [cap for cap in _CAP_RE.findall(command) if cap not in original]
            wrong = [cap for cap in caps if _command_of(engine).count(cap) > 1]
            if wrong or not caps:
                return f"thread caps doubled in the engine command: {wrong or 'script added none'}", kind
    if row is None:
        return "no request row", kind
    if not ran:
        return f"request row lacks {field}=done (got {row.get(field)!r}, miss {row.get('script_leg_miss')!r})", kind
    if row.get("script_leg_miss"):
        return f"request row carries script_leg_miss={row['script_leg_miss']}", kind
    if engine_deny is not None and (kind != "deny" or advised):
        return None, "denied first by " + (engine_deny.strip().splitlines() or ["(no reason)"])[0][:100]
    return None, kind


def _ran_direct(leg: str, row: dict | None) -> bool:
    """Whether the leg's host gave no answer and the engine started the script itself."""
    return str((row or {}).get(f"script_leg_{leg.replace('-', '_')}")).startswith("direct:")


def _not_started(leg: str, row: dict | None) -> bool:
    if not row:
        return False
    return (_ran_direct(leg, row) or row.get(f"script_leg_{leg.replace('-', '_')}") == "not_started"
            or "not_started" in str(row.get("script_leg_miss") or ""))


def _engine_call(payload: dict, env: dict, before=None) -> tuple[object, str, dict | None]:
    """(engine answer, its stderr, its request row) of one hook-run call in its own temp repo."""
    seen: dict = {}

    def after(cwd: Path, session_id: str) -> None:
        seen["row"] = _request_row(cwd, session_id)

    answer, stderr, _ = _run_side(hook_run_argv(), payload, "nati", {"git": True}, env,
                                  session_env=_SESSION_VAR, before=before, after=after)
    return answer, stderr, seen.get("row")


def _plain_case(script_argv: list[str], case: dict, env: dict) -> tuple[object, object, str, dict | None]:
    """(script answer, engine answer, engine stderr, request row), each side in its own temp repo."""
    setup = case.get("setup") or {}
    before = (lambda cwd: _prepare(cwd, setup)) if setup else None
    script, _, _ = _run_side(script_argv, case["payload"], "prod", {"git": True}, env,
                             session_env=_SESSION_VAR, before=before)
    engine, stderr, row = _engine_call(case["payload"], env, before)
    return script, engine, stderr, row


def _build_split(cwd: Path) -> None:
    _copy_template(_build_split_repo, cwd)


def _readme(cwd: Path) -> str:
    """The split README with `cwd` masked: the generator writes its directory into the text."""
    return (cwd / "docs" / "README.md").read_text(encoding="utf-8").replace(str(cwd), _CWD_TOKEN)


def _regenerated_readme(script_argv: list[str], case: dict, env: dict) -> str:
    """The README the script itself writes on a fresh stale split directory."""
    seen: dict = {}
    _run_side(script_argv, case["payload"], "prod", {"git": True}, env, before=_build_split,
              after=lambda cwd, _: seen.update(readme=_readme(cwd)))
    return seen["readme"]


def _autosync_case(script_argv: list[str], case: dict, env: dict) -> tuple[str | None, str, str, dict | None]:
    """(why unexplained or None, how answered, engine stderr, request row) of an autosync case.

    `mode` `autosync-engine` runs the engine alone on a stale directory; `autosync-both` runs both
    sides at once in one shared directory, then the script once more, which must write nothing.
    """
    expected = _regenerated_readme(script_argv, case, env)
    if expected == _SPLIT_FILES["README.md"]:
        return "the script left the stale README as it was", "silent", "", None
    seen: list = []

    def after(cwd: Path, session_id: str) -> None:
        stamp = (cwd / "docs" / "README.md").stat().st_mtime_ns
        seen.append((_readme(cwd), stamp, seen[0][2] if seen else _request_row(cwd, session_id)))

    engine, stderr, _ = _run_side(
        hook_run_argv(), case["payload"], "nati", {"git": True}, env, session_env=_SESSION_VAR, before=_build_split,
        after=after, beside=None if case["mode"] == "autosync-engine" else script_argv)
    readme, _, row = seen[0]
    why, how = judge_script_leg("postuse-split-readme-autosync", {"payload": case["payload"]}, {}, engine, row)
    if readme != expected:
        why = "README differs from the script's own regeneration"
    elif seen[-1] != seen[0]:
        why = "a further pass wrote the README again"
    return why, how if how.startswith("denied first") else "readme", stderr, row


def script_leg_cases(corpus_dir: Path, cases_path: Path, legs: tuple) -> tuple[list[dict], set]:
    """(cases, legs whose script never answers): the declared cases, then one case per saved payload
    and leg whose rule admits it. A row with `never_answers` is that leg's reason, not a case."""
    rows = json.loads(cases_path.read_text(encoding="utf-8")) if cases_path.is_file() else []
    declared = [row for row in rows if "never_answers" not in row]
    if not declared:
        raise Refusal(f"refused: no script-leg cases in {cases_path}")
    cases = [dict(row, name=f"{row['leg']} {row['why']}") for row in declared]
    for path in sorted(corpus_dir.glob("*.json")):
        payload, _ = split_parity(json.loads(path.read_text(encoding="utf-8")))
        cases.extend({"leg": leg, "name": f"{leg} {path.name}", "payload": payload}
                     for leg in legs if _plugin_script_legs().could_act(leg, payload))
    return cases, {row["leg"] for row in rows if "never_answers" in row}


def check_script_legs(plugin_root: Path, corpus_dir: Path | None = None,
                      cases_path: Path | None = None) -> tuple[int, int, str]:
    """(unexplained count, starts, report) of the `--script-legs` mode."""
    corpus_dir = CORPUS_DIR if corpus_dir is None else corpus_dir
    cases_path = SCRIPT_CASES_PATH if cases_path is None else cases_path
    legs = _leg_names()
    hook_run_argv()
    cases, mute = script_leg_cases(corpus_dir, cases_path, legs)
    env = {**os.environ, "CLAUDE_PLUGIN_ROOT": str(plugin_root)}
    for payload in _WARMUP:
        _engine_call(_expand_home(payload), env)
    lines: list[str] = []
    answered: set = set()
    total = unexplained = starts = 0
    calls = {leg: [0, 0] for leg in legs}
    for turn in (1, 2):
        for case in cases:
            leg, name = case["leg"], f"{case['name']} [{turn}]"
            case = {**case, "payload": _expand_home(case["payload"])}
            case_env = {**env, **case.get("env", {})}
            script = plugin_root / "hooks" / "scripts" / f"{leg}.py"
            argv = [_python(), str(script)]
            total += 1
            if not script.is_file():
                unexplained += 1
                lines.append(f"{name}: unexplained: no script at {script}")
                continue
            for attempt in (1, 2):
                if case.get("mode"):
                    why, how, stderr, row = _autosync_case(argv, case, case_env)
                else:
                    said, engine, stderr, row = _plain_case(argv, case, case_env)
                    why, how = judge_script_leg(leg, case, said, engine, row)
                if _NO_DISPATCH_MARKER in stderr:
                    why = f"native did not dispatch: {stderr.strip().splitlines()[-1]}"
                started = int(row is None or bool(row.get("started_host")) or _ran_direct(leg, row))
                starts += started
                calls[leg][0] += 1
                calls[leg][1] += started
                if attempt == 2 or not _not_started(leg, row):
                    break
                lines.append(f"{name}: rerun: the leg's host did not answer")
            if why:
                unexplained += 1
                lines.append(f"{name}: unexplained: {why}")
            else:
                lines.append(f"{name}: {how}")
                if how in ("deny", "context", "rewrite", "readme"):
                    answered.add(leg)
    for leg in legs:
        if leg in mute and leg in answered:
            unexplained += 1
            lines.append(f"{leg}: unexplained: the case file says its script never answers, and it did")
        elif leg not in mute and leg not in answered:
            unexplained += 1
            lines.append(f"{leg}: unexplained: no deny, context, rewrite or README case its own script answered")
    lines.extend(f"{leg}: {ran} calls, {started} starts" for leg, (ran, started) in calls.items())
    lines.append(f"script-legs: {total} cases, {unexplained} unexplained, {starts} starts")
    return unexplained, starts, "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--corpus", action="store_true")
    parser.add_argument("--applicability", action="store_true")
    parser.add_argument("--tree", action="store_true")
    parser.add_argument("--script-legs", action="store_true")
    parser.add_argument("--event")
    parser.add_argument("--fixture", type=Path)
    args = parser.parse_args(argv)
    if not (args.corpus or args.applicability or args.script_legs or (args.event and args.fixture)):
        parser.error("give --corpus, --applicability, --script-legs, or --event and --fixture")
    if args.tree and (args.applicability or not args.corpus):
        parser.error("--tree applies to --corpus")
    try:
        plugin_root = resolve_plugin_root()
        if args.script_legs:
            unexplained, starts, report = check_script_legs(plugin_root)
            print(report)
            return 1 if unexplained or starts else 0
        if args.applicability:
            wrong, report = check_applicability(plugin_root)
            print(report)
            return 1 if wrong else 0
        if args.corpus:
            unexplained, report = check_corpus(plugin_root, tree=args.tree, only_event=args.event)
            print(report)
            return 1 if unexplained else 0
        passed, report = check(args.event, args.fixture, plugin_root)
    except Refusal as refusal:
        print(refusal)
        return 2
    print(report)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
