"""Read every hook registration Claude Code would load, and judge which ones start an interpreter.

Sources: user `settings.json`/`settings.local.json`, the project's `.claude/` pair, the managed settings
files, and the hook files of every installed plugin `enabledPlugins` turns on. A source that cannot be
read is yielded as a `SourceError`, never skipped. `lookup` answers whether a script is registered on
the `hooks.foreign_hook` route. Variables expand from the caller's environment, never this process's.
Imports nothing from the op machinery.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Iterator, Mapping, NamedTuple, Optional, Union

from coordinator_core._settings_home import settings_home
from coordinator_core.atomic_replace import atomic_write_bytes

ROUTE_OP = "hooks.foreign_hook"

FOUND = "found"
REMOVED = "removed"
UNSEEN = "unseen"

GUARD_LANE = "hook-guard"
ADVISORY_LANE = ""

_ADVISORY_WORD = "--advisory"
_REPEATABLE_WORD = "--repeatable"
_SETTINGS_NAMES = ("settings.json", "settings.local.json")
_INTERPRETERS = frozenset({"py", "node", "bash", "sh", "pwsh", "powershell", "cmd"})
_SCRIPT_SUFFIXES = (".cmd", ".bat", ".ps1", ".sh", ".py")
_LAUNCHER_SUFFIXES = (".exe", ".cmd", ".bat", ".ps1")
_TOKEN = re.compile(r"""(?P<sep>&&|\|\||[;|&\n])|(?P<word>(?:"[^"]*"|'[^']*'|[^\s;|&"'])+)""")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# Words that precede the real head of a simple command without replacing it.
_PREFIX_WORDS = frozenset({"env", "exec", "command", "nohup", "setsid", "time", "if", "then", "else", "elif", "do", "while", "until", "!", "{"})
_VARIABLE = re.compile(r"\$\{([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)|%([A-Za-z_][\w()]*)%")
_TILDE = re.compile(r"""(^|[\s"'=(])~(?=$|[\\/\s"'])""")


class Registration(NamedTuple):
    """One `type: command` hook. `args` is None for the single-string command form.

    `command`/`args` are expanded; `raw_command`/`raw_args` are as written. `plugin_root` is set only
    for a plugin's hook. `timeout` is the registration's own, in seconds, when it gives one, and
    `on_failure` is the entry's `onFailure` as written.
    """

    source: Path
    owner_root: Path
    event: str
    matcher: str
    command: str
    args: Optional[tuple[str, ...]]
    timeout: Optional[float] = None
    plugin_root: Optional[Path] = None
    raw_command: str = ""
    raw_args: Optional[tuple[str, ...]] = None
    on_failure: Optional[str] = None


class SourceError(NamedTuple):
    """A registration source that exists, or is expected, and could not be read."""

    source: Path
    message: str


class InterpreterCall(NamedTuple):
    """The interpreter a registration starts, the Python script it names, if any, and the words
    between the two (`options`) and after the script (`args`)."""

    head: str
    script: Optional[str]
    options: tuple[str, ...] = ()
    args: tuple[str, ...] = ()


class RouteCommand(NamedTuple):
    """What a `hooks.foreign_hook` registration runs. `interpreter` is None for the one-path form."""

    interpreter: Optional[str]
    script: str
    args: tuple[str, ...]


class Lookup(NamedTuple):
    """`status` is `found` (with the registration and its command), `removed` or `unseen`."""

    status: str
    registration: Optional[Registration] = None
    command: Optional[RouteCommand] = None


Item = Union[Registration, SourceError]


def _read_json(path: Path) -> tuple[Optional[dict], Optional[SourceError]]:
    """`(object, None)`, `(None, None)` for an absent file, or `(None, error)`."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, NotADirectoryError):
        return None, None
    except (OSError, ValueError) as exc:
        return None, SourceError(path, str(exc))
    if not isinstance(data, dict):
        return None, SourceError(path, "not a JSON object")
    return data, None


def _env_value(env: Mapping[str, str], name: str) -> Optional[str]:
    value = env.get(name)
    if value is None and os.name == "nt":
        folded = name.upper()
        value = next((v for k, v in env.items() if k.upper() == folded), None)
    return value or None


def _expand(
    text: str, plugin_root: Optional[Path], project_root: Path, env: Optional[Mapping[str, str]] = None
) -> str:
    """`$NAME`, `${NAME}`, `%NAME%` and a word-leading `~`, from `env` plus the two CLAUDE_ roots.
    A name the caller does not have stays as written."""
    env = env or {}
    roots = {"CLAUDE_PROJECT_DIR": project_root.as_posix()}
    if plugin_root is not None:
        roots["CLAUDE_PLUGIN_ROOT"] = plugin_root.as_posix()

    def variable(match: re.Match) -> str:
        name = match.group(1) or match.group(2) or match.group(3)
        if name in roots:
            return roots[name]
        value = _env_value(env, name)
        return match.group(0) if value is None else value

    home = _env_value(env, "HOME") or _env_value(env, "USERPROFILE")
    if home:
        text = _TILDE.sub(lambda m: m.group(1) + home, text)
    return _VARIABLE.sub(variable, text)


def caller_config_home(env: Mapping[str, str]) -> Optional[Path]:
    """The caller's Claude config folder: its `CLAUDE_CONFIG_DIR`, else `.claude` under its home.
    None when the environment names neither."""
    configured = _env_value(env, "CLAUDE_CONFIG_DIR")
    if configured:
        return Path(configured)
    names = ("USERPROFILE", "HOME") if os.name == "nt" else ("HOME",)
    home = next((v for v in (_env_value(env, n) for n in names) if v), None)
    return Path(home) / ".claude" if home else None


def managed_settings_dir() -> Path:
    """The fixed folder Claude Code reads managed settings from on this OS."""
    if sys.platform == "win32":
        return Path(r"C:\Program Files\ClaudeCode")
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode")
    return Path("/etc/claude-code")


def _managed_files() -> list[Path]:
    """`managed-settings.json`, then the `managed-settings.d` drop-ins in name order."""
    base = managed_settings_dir()
    try:
        drop_ins = sorted((base / "managed-settings.d").glob("*.json"))
    except OSError:
        drop_ins = []
    return [base / "managed-settings.json", *drop_ins]


def _from_hooks(
    hooks: Any,
    source: Path,
    owner_root: Path,
    plugin_root: Optional[Path],
    project_root: Path,
    env: Optional[Mapping[str, str]],
) -> Iterator[Item]:
    if hooks is None:
        return
    if not isinstance(hooks, dict):
        yield SourceError(source, "'hooks' is not an object")
        return
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            yield SourceError(source, f"hooks.{event} is not a list")
            continue
        for group in groups:
            entries = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(entries, list):
                yield SourceError(source, f"hooks.{event} has a group without a 'hooks' list")
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    yield SourceError(source, f"hooks.{event} has a hook that is not an object")
                    continue
                if entry.get("type", "command") != "command":
                    continue
                command, args = entry.get("command"), entry.get("args")
                if not isinstance(command, str) or not (args is None or isinstance(args, list)):
                    yield SourceError(source, f"hooks.{event} has a command hook of the wrong shape")
                    continue
                timeout = entry.get("timeout")
                on_failure = entry.get("onFailure")
                raw_args = None if args is None else tuple(str(a) for a in args)
                yield Registration(
                    source,
                    owner_root,
                    str(event),
                    str(group.get("matcher") or ""),
                    _expand(command, plugin_root, project_root, env),
                    None if raw_args is None else tuple(_expand(a, plugin_root, project_root, env) for a in raw_args),
                    timeout if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) else None,
                    plugin_root,
                    command,
                    raw_args,
                    on_failure if isinstance(on_failure, str) else None,
                )


def _install_root(key: str, install: Path, home: Path) -> Union[Path, SourceError, None]:
    """The plugin directory for an `installPath`: a marketplace root resolves to its entry's `source`,
    and a dangling path to its cache-less or `<home>/plugins/<marketplace>/<plugin>` twin. None when no
    directory exists; a `SourceError` when the marketplace manifest that names it cannot be read."""
    name, _, market = key.partition("@")
    if not install.is_dir():
        tries = []
        if "cache" in install.parts:
            tries.append(Path(*[p for p in install.parts if p != "cache"]))
        if name and market:
            tries.append(home / "plugins" / market / name)
        return next((t for t in tries if t.is_dir()), None)
    if (install / ".claude-plugin" / "plugin.json").is_file():
        return install
    manifest, error = _read_json(install / ".claude-plugin" / "marketplace.json")
    if error is not None:
        return error
    entries = (manifest or {}).get("plugins")
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and entry.get("name") == name and isinstance(entry.get("source"), str):
            source = install / entry["source"]
            if source.is_dir():
                return source
    return install


def _path_key(path: Union[str, Path]) -> str:
    return os.path.normcase(os.path.realpath(path))


def _enabled_plugin_roots(home: Path, project_root: Path, enabled: set[str]) -> Iterator[Union[Path, SourceError]]:
    listing = home / "plugins" / "installed_plugins.json"
    data, error = _read_json(listing)
    if error is not None:
        yield error
    if data is None:
        return
    plugins = data.get("plugins")
    if not isinstance(plugins, dict):
        yield SourceError(listing, "'plugins' is not an object")
        return
    for key in sorted(enabled):
        for install in plugins.get(key) or []:
            if not (isinstance(install, dict) and install.get("installPath")):
                yield SourceError(listing, f"{key}: an install entry has no installPath")
                continue
            scoped_to = install.get("projectPath")
            if install.get("scope") in ("project", "local") and (
                not scoped_to or _path_key(scoped_to) != _path_key(project_root)
            ):
                continue
            root = _install_root(key, Path(install["installPath"]), home)
            if root is None:
                yield SourceError(listing, f"{key}: install directory {install['installPath']} is missing")
                continue
            yield root  # a directory, or the SourceError that kept it from being resolved


def _declared_hooks(manifest: Optional[dict]) -> list:
    declared = (manifest or {}).get("hooks")
    return declared if isinstance(declared, list) else [declared]


def _from_plugin(root: Path, project_root: Path, env: Optional[Mapping[str, str]]) -> Iterator[Item]:
    """`hooks/hooks.json`, plus whatever the plugin manifest's `hooks` field names or inlines."""
    files = [root / "hooks" / "hooks.json"]
    manifest_path = root / ".claude-plugin" / "plugin.json"
    manifest, error = _read_json(manifest_path)
    if error is not None:
        yield error
    for item in _declared_hooks(manifest):
        if isinstance(item, str):
            named = root / item
            if not named.exists():
                yield SourceError(named, "named by plugin.json and missing")
            files.append(named)
        elif isinstance(item, dict):
            yield from _from_hooks(item.get("hooks", item), manifest_path, root, root, project_root, env)
    seen: set[str] = set()
    for path in files:
        if _path_key(path) in seen:
            continue
        seen.add(_path_key(path))
        data, error = _read_json(path)
        if error is not None:
            yield error
        if data is not None:
            yield from _from_hooks(data.get("hooks"), path, root, root, project_root, env)


def iter_registrations(
    home: Path, project_root: Path, env: Optional[Mapping[str, str]] = None
) -> Iterator[Item]:
    """Every command hook registration, and every unreadable source, for one project.

    `home` is the Claude config directory (`~/.claude`); it owns the user-settings registrations,
    `project_root` owns the project's, the managed folder owns the managed ones, and a plugin's
    directory owns its own. `env` is the caller's environment; without it only the two CLAUDE_
    roots expand.
    """
    home, project_root = Path(home), Path(project_root)
    enabled: dict[str, Any] = {}
    seen: set[str] = set()
    sources = [(d / n, o) for d, o in ((home, home), (project_root / ".claude", project_root)) for n in _SETTINGS_NAMES]
    sources += [(path, managed_settings_dir()) for path in _managed_files()]
    for path, owner in sources:
        if _path_key(path) in seen:
            continue
        seen.add(_path_key(path))
        data, error = _read_json(path)
        if error is not None:
            yield error
        if data is None:
            continue
        flags = data.get("enabledPlugins")
        if isinstance(flags, dict):
            enabled.update(flags)
        elif flags is not None:
            yield SourceError(path, "'enabledPlugins' is not an object")
        yield from _from_hooks(data.get("hooks"), path, owner, None, project_root, env)

    roots: set[str] = set()
    on = {key for key, flag in enabled.items() if flag}
    for root in _enabled_plugin_roots(home, project_root, on):
        if isinstance(root, SourceError):
            yield root
        elif _path_key(root) not in roots:
            roots.add(_path_key(root))
            yield from _from_plugin(root, project_root, env)


def _segments_of(command: str, args: Optional[tuple[str, ...]]) -> list[list[str]]:
    if args is not None:
        return [[command, *args]]
    segments: list[list[str]] = [[]]
    for match in _TOKEN.finditer(command):
        if match.group("sep"):
            segments.append([])
        else:
            segments[-1].append(match.group("word").replace('"', "").replace("'", ""))
    return segments


def _segments(registration: Registration) -> list[list[str]]:
    """The argv of each simple command the registration runs."""
    return _segments_of(registration.command, registration.args)


def _basename(word: str) -> str:
    name = re.split(r"[\\/]", word)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _is_interpreter(word: str) -> bool:
    name = _basename(word)
    stem = name
    for suffix in _LAUNCHER_SUFFIXES:
        stem = stem.removesuffix(suffix)
    if stem == "hook-run":
        return False
    return name.startswith("python") or name in _INTERPRETERS or name.endswith(_SCRIPT_SUFFIXES)


def interpreter_call(registration: Registration) -> Optional[InterpreterCall]:
    """The first interpreter the registration starts, judged by the head word of each simple command."""
    for words in _segments(registration):
        if registration.args is None and words:
            words = [words[0].lstrip("("), *words[1:]]
        while words and (not words[0] or _ASSIGNMENT.match(words[0]) or _basename(words[0]) in _PREFIX_WORDS):
            words = words[1:]
        if words and _is_interpreter(words[0]):
            at = next((i for i, w in enumerate(words) if w.lower().endswith(".py")), None)
            if at is None:
                return InterpreterCall(words[0], None)
            return InterpreterCall(words[0], words[at], tuple(words[1:at]), tuple(words[at + 1 :]))
    return None


def starts_interpreter(registration: Registration) -> bool:
    """True when running the registration's command starts an interpreter process."""
    return interpreter_call(registration) is not None


def _guard_count(rest: list[str]) -> int:
    """invariant: counts as `door_guard_count` in `warm/door/door.c` does."""
    paths = rest[:-1]
    if not paths or rest[-1] != _REPEATABLE_WORD or any(p.startswith("-") for p in paths):
        return 0
    if len(paths) > 1 and not all(p.lower().endswith(".py") for p in paths):
        return 0
    return len(paths)


def _route_line(registration: Registration) -> Optional[tuple[Optional[str], tuple[RouteCommand, ...]]]:
    command = registration.raw_command or registration.command
    args = registration.raw_args if registration.raw_command else registration.args
    for words in _segments_of(command, args):
        if ROUTE_OP not in words:
            continue
        at = words.index(ROUTE_OP)
        advisory, rest = _ADVISORY_WORD in words[:at], words[at + 1 :]
        lane = ADVISORY_LANE if advisory else GUARD_LANE if _guard_count(rest) else None
        if rest and rest[0] not in ("--", _REPEATABLE_WORD):
            paths = rest[:-1] if not advisory and _guard_count(rest) > 1 else rest[:1]
            return lane, tuple(RouteCommand(None, path, ()) for path in paths)
        if len(rest) >= 3 and rest[0] == "--" and not rest[2].startswith("-"):
            return lane, (RouteCommand(rest[1], rest[2], tuple(rest[3:])),)
    return None


def _route_commands(registration: Registration) -> tuple[RouteCommand, ...]:
    """What a route line names: each path of a `--repeatable` line, else the first path or the
    `-- <interpreter> <script> [args]` command. Empty for any other shape, interpreter options included."""
    line = _route_line(registration)
    return () if line is None else line[1]


def route_lane(registration: Registration) -> Optional[str]:
    """`ADVISORY_LANE` for an `--advisory` route line, `GUARD_LANE` for a `--repeatable` one, and None
    for a line the door starts directly or that is no route."""
    line = _route_line(registration)
    return None if line is None else line[0]


def _script_path(
    text: str, plugin_root: Optional[Path], project_root: Path, env: Mapping[str, str]
) -> Optional[str]:
    """The absolute script path `text` names, or None while a variable or `~` in it is unexpanded."""
    path = _expand(text, plugin_root, project_root, env)
    if _VARIABLE.search(path) or path.startswith("~"):
        return None
    return path if os.path.isabs(path) else os.path.join(str(project_root), path)


def _expanded_command(
    words: RouteCommand, plugin_root: Optional[Path], project_root: Path, env: Mapping[str, str]
) -> Optional[RouteCommand]:
    script = _script_path(words.script, plugin_root, project_root, env)
    if script is None:
        return None

    def expand(word: str) -> str:
        return _expand(word, plugin_root, project_root, env)

    interpreter = None if words.interpreter is None else expand(words.interpreter)
    return RouteCommand(interpreter, script, tuple(map(expand, words.args)))


class _Scan(NamedTuple):
    routes: tuple[tuple[Registration, RouteCommand], ...]
    errors: tuple[SourceError, ...]
    stamps: dict[str, Optional[tuple[int, int]]]


_cache: dict[tuple[str, str], _Scan] = {}


def _stamp(path: str) -> Optional[tuple[int, int]]:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _watched(home: Path, project_root: Path) -> dict[str, Optional[tuple[int, int]]]:
    """A stamp for every file or folder a registration can come from, registering anything or not.
    Each is stamped before it is read, so a later write is noticed."""
    stamps: dict[str, Optional[tuple[int, int]]] = {}

    def add(path: Path) -> Path:
        stamps.setdefault(str(path), _stamp(str(path)))
        return path

    for directory in (home, project_root / ".claude"):
        for name in _SETTINGS_NAMES:
            add(directory / name)
    add(managed_settings_dir() / "managed-settings.d")
    for path in _managed_files():
        add(path)
    data, _error = _read_json(add(home / "plugins" / "installed_plugins.json"))
    plugins = (data or {}).get("plugins")
    for key, installs in plugins.items() if isinstance(plugins, dict) else ():
        for install in installs if isinstance(installs, list) else ():
            path = install.get("installPath") if isinstance(install, dict) else None
            if not path:
                continue
            installed = add(Path(path))
            add(installed / ".claude-plugin" / "marketplace.json")
            found = _install_root(key, installed, home)
            root = found if isinstance(found, Path) else installed
            add(root / "hooks" / "hooks.json")
            manifest, _error = _read_json(add(root / ".claude-plugin" / "plugin.json"))
            for item in _declared_hooks(manifest):
                if isinstance(item, str):
                    add(root / item)
    return stamps


def _scan(home: Path, project_root: Path) -> _Scan:
    """This project's registrations of the route, rescanned when a watched file changes."""
    cache_key = (str(home), str(project_root))
    cached = _cache.get(cache_key)
    if cached is not None and all(_stamp(p) == s for p, s in cached.stamps.items()):
        return cached
    stamps = _watched(home, project_root)
    routes, errors = [], []
    for item in iter_registrations(home, project_root):
        if isinstance(item, SourceError):
            errors.append(item)
            continue
        routes.extend((item, words) for words in _route_commands(item))
    scan = _Scan(tuple(routes), tuple(errors), stamps)
    _remember(home, project_root, scan.routes)
    if errors:
        _cache.pop(cache_key, None)
    else:
        _cache[cache_key] = scan
    return scan


def _seen_path() -> Path:
    return settings_home() / "state" / "hook-registrations-seen.json"


def _seen() -> set[tuple[str, ...]]:
    """The recorded `(config home, project, source, event, raw script, plugin root)` rows."""
    try:
        data, _error = _read_json(_seen_path())
    except ValueError:
        return set()
    rows = (data or {}).get("seen")
    return {
        tuple(row)
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, list) and len(row) == 6 and all(isinstance(v, str) for v in row)
    }


def _remember(home: Path, project_root: Path, routes: tuple) -> None:
    """Record what the scan saw, scripts as written so no environment value is stored. A failed
    write only costs a later `removed` answer, which then reads `unseen`."""
    rows = {
        (str(home), str(project_root), str(r.source), r.event, words.script, str(r.plugin_root or ""))
        for r, words in routes
    }
    known = _seen()
    if rows <= known:
        return
    try:
        path = _seen_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, json.dumps({"seen": sorted(known | rows)}).encode("utf-8"))
    except (OSError, ValueError) as exc:
        print(f"[hook_registrations] seen registrations not saved: {exc}", file=sys.stderr)


def _still_names(
    source: Path, event: str, wanted: str, plugin_root: Optional[Path], project_root: Path, env: Mapping[str, str]
) -> bool:
    """True unless `source` is readable now and provably no longer registers `wanted` for `event`."""
    data, error = _read_json(source)
    if error is not None or data is None:
        return True
    blocks = [data.get("hooks")]
    if source.name == "plugin.json":
        blocks = [i.get("hooks", i) for i in _declared_hooks(data) if isinstance(i, dict)]
    for block in blocks:
        for item in _from_hooks(block, source, source.parent, plugin_root, project_root, None):
            if isinstance(item, SourceError):
                return True
            if item.event != event:
                continue
            for words in _route_commands(item):
                script = _script_path(words.script, plugin_root, project_root, env)
                if script is None or _path_key(script) == wanted:
                    return True
    return False


def _was_removed(
    home: Path, project_root: Path, event: str, wanted: str, env: Mapping[str, str]
) -> bool:
    removed = False
    for seen_home, seen_project, source, seen_event, raw, root in _seen():
        if (seen_home, seen_project, seen_event) != (str(home), str(project_root), event):
            continue
        plugin_root = Path(root) if root else None
        script = _script_path(raw, plugin_root, project_root, env)
        if script is None or _path_key(script) != wanted:
            continue
        if _still_names(Path(source), event, wanted, plugin_root, project_root, env):
            return False
        removed = True
    return removed


def _other_version(script: str, registered: str, plugin_root: Optional[Path]) -> bool:
    """True when `script` is the registered file's twin in another version folder of the same
    cached plugin (`cache/<marketplace>/<plugin>/<version>`)."""
    if plugin_root is None:
        return False
    root = Path(_path_key(plugin_root))
    parts = [p.lower() for p in root.parts]
    if "cache" not in parts or len(parts) - parts.index("cache") < 4:
        return False
    try:
        old = Path(_path_key(script)).relative_to(root.parent).parts
        new = Path(_path_key(registered)).relative_to(root).parts
    except ValueError:
        return False
    return len(old) > 1 and old[1:] == new


def _matches(matcher: str, subject: Optional[str]) -> bool:
    if subject is None or matcher in ("", "*"):
        return True
    try:
        return re.search(matcher, subject) is not None
    except re.error:
        return True


def route_registrations(
    caller_env: Mapping[str, str], project_root: Path
) -> list[tuple[Registration, RouteCommand]]:
    """Every registration of the route this caller and project can see, its command expanded: one
    pair per script a registration names."""
    home = caller_config_home(caller_env)
    if home is None:
        return []
    project_root = Path(project_root)
    expanded = (
        (r, _expanded_command(words, r.plugin_root, project_root, caller_env))
        for r, words in _scan(home, project_root).routes
    )
    return [(r, command) for r, command in expanded if command is not None]


def lookup(
    event: str,
    script: str,
    caller_env: Mapping[str, str],
    project_root: Path,
    subject: Optional[str] = None,
) -> Lookup:
    """Whether the route's `script` is registered for the hook event named `event`.

    `found` carries the registration and its expanded command; `subject` (what the matcher is tested
    against) only chooses between several. `removed`: a file that registered it before is readable
    and no longer does. `unseen`: anything else, unreadable sources included; the caller starts the
    script itself.
    """
    home = caller_config_home(caller_env)
    project_root = Path(project_root)
    wanted_path = _script_path(script, None, project_root, caller_env)
    if home is None or wanted_path is None:
        return Lookup(UNSEEN)
    wanted = _path_key(wanted_path)
    live = [(r, c) for r, c in route_registrations(caller_env, project_root) if r.event == event]
    named = [(r, c) for r, c in live if _path_key(c.script) == wanted] or [
        (r, c) for r, c in live if _other_version(wanted_path, c.script, r.plugin_root)
    ]
    if named:
        registration, command = next((p for p in named if _matches(p[0].matcher, subject)), named[0])
        return Lookup(FOUND, registration, command)
    if _scan(home, project_root).errors or not _was_removed(home, project_root, event, wanted, caller_env):
        return Lookup(UNSEEN)
    return Lookup(REMOVED)
