#!/usr/bin/env python3
"""check-dispatch-event-parity.py: do hook-run's hooks.dispatch_event and production hook-dispatch.py agree on one payload.

Usage: check-dispatch-event-parity.py --event <Event> --fixture <json>
       check-dispatch-event-parity.py --corpus [--tree]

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
"""

from __future__ import annotations

import argparse
import difflib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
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
    from coordinator_core.hooks.event_dispatch import dispatch_event
    print(json.dumps(dispatch_event(json.load(sys.stdin))))
except Exception as exc:
    print("{_TREE_FAILED_MARKER}: " + repr(exc), file=sys.stderr)
"""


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


def production_only_legs(plugin_root: Path, event: str, subject: str, ledger: dict | None = None) -> list[str]:
    """Manifest script legs matching `subject` with no native op in the ledger; aggregators are not listed.

    `subject` is what the harness matches the event on (see `matcher_subject`).
    A leg the ledger maps to a native op is dropped; a leg with a reason or no entry stays listed.
    """
    legs = _manifest_legs(plugin_root, event, subject)
    if ledger is None:
        return legs
    return [leg for leg in legs if not getattr(_ledger_entry(ledger, _leg_key(leg)), "native_op", None)]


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


def make_foreign_cwd() -> Path:
    """A fresh temp dir with no `.git` in it or any ancestor."""
    tmp = Path(tempfile.mkdtemp(prefix="dispatch-parity-")).resolve()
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
    """`text` with the side's cwd (plain and JSON-escaped) and session id replaced by fixed tokens."""
    for raw in (str(cwd), json.dumps(str(cwd))[1:-1]):
        text = text.replace(raw, _CWD_TOKEN)
    return text.replace(session_id, _SID_TOKEN)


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


def _init_git_cwd(repo: Path) -> None:
    """A repo on branch main with docs/plans/, a docs/README.md Plans heading and one commit."""
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / "docs" / "README.md").write_text("# Docs\n\n## Plans\n", encoding="utf-8")
    _git(["init", "-q", "-b", "main"], repo)
    _git(["add", "docs/README.md"], repo)
    _git(["commit", "-qm", "init"], repo)


def _mask_minted_tails(text: str) -> str:
    """`text` with the random tail of the frontmatter plan_id and deliverable_id lines masked."""
    block = _FRONTMATTER_RE.match(text)
    if block is None:
        return text
    return _MINTED_TAIL_RE.sub(r"\g<1><TAIL>\g<2>", block.group(0)) + text[block.end():]


def _side_files(repo: Path, session_id: str) -> dict:
    """{relative path: masked content} of every file in a side's repo."""
    files = {}
    for path in sorted(repo.rglob("*")):
        rel = path.relative_to(repo)
        if rel.parts[0] in _UNCOMPARED_DIRS or not path.is_file():
            continue
        text = path.read_bytes().decode("utf-8", errors="backslashreplace").replace("\r\n", "\n")
        files[rel.as_posix()] = _mask_minted_tails(_mask(text, repo, session_id))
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


def _run_side(argv: list[str], payload: dict, side: str, tree: bool = False) -> tuple[object, str, dict]:
    """(normalised masked stdout, stderr, files) of one side run with its own cwd and session id.

    `files` is filled only for a `_parity.cwd` of `git`. `tree` puts the side's door-forwarded env in the
    payload, as the door does.
    """
    control = payload.get("_parity") or {}
    payload = {key: value for key, value in payload.items() if key != "_parity"}
    git_cwd = control.get("cwd") == "git"
    tmp = make_foreign_cwd()
    # trap: the scaffolder writes the repo's folder name into a plan, so both sides' repos share one.
    cwd = tmp / _GIT_CWD_NAME if git_cwd else tmp
    session_id = _session_id(side)
    files: dict = {}
    try:
        if git_cwd:
            _init_git_cwd(cwd)
        env = _side_env(session_id, git_cwd)
        sent = side_payload(payload, cwd, session_id)
        if tree:
            sent["env"] = {**forwarded_env(env), **sent.get("env", {})}
        stdout, stderr = _run(argv, _body(sent, control.get("cut_after")), cwd, env)
        if git_cwd:
            files = _side_files(cwd, session_id)
    finally:
        _remove_tree(tmp)
    masked = _mask(stdout, cwd, session_id)
    if sent.get("agent_id") != payload.get("agent_id"):
        masked = masked.replace(sent["agent_id"], _AGENT_TOKEN)
    return normalise(masked), stderr, files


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
    return [sys.executable, "-c", _TREE_CHILD, str(_REPO_ROOT)]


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
    payload = _expand_home(payload)
    tool_name = payload.get("tool_name") or ""
    ledger = load_ledger()
    legs = production_only_legs(plugin_root, event, matcher_subject(event, payload), ledger)
    shown, missing = leg_descriptions(legs, ledger)
    header = f"event={event} tool={tool_name} plugin_root={plugin_root}\nPRODUCTION_ONLY_LEGS: {', '.join(shown) or '(none)'}"
    if missing:
        line = f"no ledger reason for production-only leg(s): {', '.join(missing)}"
        return "unexplained", f"{header}\n{line}", line
    hook_run = None if tree else hook_run_argv()
    production, _, production_files = _run_side(
        [sys.executable, str(plugin_root / "hooks" / "scripts" / "hook-dispatch.py"), event], payload, "prod")
    native, native_err, native_files = _run_side(tree_argv() if tree else hook_run, payload, "nati", tree)
    if _NO_DISPATCH_MARKER in native_err or (tree and _TREE_FAILED_MARKER in native_err):
        line = f"native did not dispatch: {native_err.strip().splitlines()[-1]}"
        return "unexplained", f"{header}\n{line}", line
    if production_files != native_files:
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
    diff = "\n".join(difflib.unified_diff(
        render(production), render(native), fromfile="production hook-dispatch.py",
        tofile=f"{'tree' if tree else 'hook-run'} {_DOOR_OP}", lineterm=""))
    return "unexplained", f"{header}\n{diff}", "unexplained diff"


def check(event: str, fixture: Path, plugin_root: Path) -> tuple[bool, str]:
    """(passed, report) for one fixture; an equal or recorded verdict passes."""
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    kind, report, _ = evaluate(event, payload, plugin_root)
    return kind != "unexplained", report


def check_corpus(plugin_root: Path, corpus_dir: Path | None = None, tree: bool = False) -> tuple[int, str]:
    """(unexplained count, report) over every payload in the saved corpus."""
    corpus_dir = CORPUS_DIR if corpus_dir is None else corpus_dir
    files = sorted(corpus_dir.glob("*.json"))
    if not files:
        raise Refusal(f"refused: no saved payloads under {corpus_dir}")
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
    (repo / "tracked.txt").write_text("a\n", encoding="utf-8")
    _git(["init", "-q"], repo)
    _git(["add", "tracked.txt"], repo)
    _git(["commit", "-qm", "init"], repo)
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
    work = Path(tempfile.mkdtemp(prefix="dispatch-applicability-")).resolve()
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
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload.pop("_parity", None)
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
            stdout, _ = _run([sys.executable, str(script)], body, repo, env)
            changed = {rel for rel, seen in _snapshot(repo).items() if before.get(rel) != seen}
            if control:
                checks += 1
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--corpus", action="store_true")
    parser.add_argument("--applicability", action="store_true")
    parser.add_argument("--tree", action="store_true")
    parser.add_argument("--event")
    parser.add_argument("--fixture", type=Path)
    args = parser.parse_args(argv)
    if not args.corpus and not args.applicability and not (args.event and args.fixture):
        parser.error("give --corpus, --applicability, or --event and --fixture")
    if args.tree and (args.applicability or not args.corpus):
        parser.error("--tree applies to --corpus")
    try:
        plugin_root = resolve_plugin_root()
        if args.applicability:
            wrong, report = check_applicability(plugin_root)
            print(report)
            return 1 if wrong else 0
        if args.corpus:
            unexplained, report = check_corpus(plugin_root, tree=args.tree)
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
