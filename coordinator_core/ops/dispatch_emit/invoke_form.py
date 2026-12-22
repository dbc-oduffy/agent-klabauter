"""One renderer from the engine's POSIX-spelled launcher command to the worker host shell's spelling.

Prompt sites spell the launcher ``"${COORDINATOR_SETTINGS_HOME:-$HOME/.agent-coordinator-settings}/bin/<cli>"``;
``bind_settings_home`` turns that into this host's path in a delivered script or staged prompt.
PowerShell parses neither the ``${VAR:-default}`` expansion nor a quoted string followed by a bare word
(``ParserError: Unexpected token``), and the Grok allow gate denies the ``&`` call operator, so the Windows
form is the bare command name -- the stage's PATH carries the settings-home bin (see the Windows preamble in
``codex_runner.workflow``). POSIX is returned byte-identical.

Trap: apply this at the one point every worker prompt passes (``codex_runner.workflow.agent``), not per
site -- prompts are also assembled at runtime inside emitted JS, where no compose-time pass can reach them.
"""
from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

from coordinator_core._settings_home import (
    LEGACY_SETTINGS_DIR_NAME,
    SETTINGS_DIR_NAME,
    default_settings_home,
    settings_home_selection,
)

POSIX = "posix"
POWERSHELL = "powershell"
GROK = "grok"
CLAUDE = "claude"

# Canonical POSIX spelling nests the default:
# ${COORDINATOR_SETTINGS_HOME:-${CLAUDE_HOME:-$HOME}/.agent-coordinator-settings}
# The flat $HOME default is the older prompt-site form. Both reach /bin/<cli>.
_SETTINGS_DEFAULT = r"(?:\$HOME|\$\{CLAUDE_HOME:-\$HOME\})"
_SETTINGS_DIR_ALT = "(?:" + "|".join(re.escape(n) for n in (SETTINGS_DIR_NAME, LEGACY_SETTINGS_DIR_NAME)) + ")"
_SETTINGS_HOME = re.compile(
    rf"\$\{{COORDINATOR_SETTINGS_HOME:-{_SETTINGS_DEFAULT}/{_SETTINGS_DIR_ALT}\}}"
)
_LAUNCHER = re.compile(
    rf'"?{_SETTINGS_HOME.pattern}/bin/([A-Za-z0-9._-]+|<[A-Za-z0-9._-]+>)"?'
)
# A bare launcher word followed by an op id (`coordinator-invoke dispatch.land_run ...`); never one already
# inside a path (`/bin/coordinator-invoke`) or a prose mention with no op.
_BARE_INVOKE = re.compile(r"(?<![\w./\\<>-])coordinator-invoke(?=[ \t]+[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*\b)")


def host_shell(os_name: str | None = None) -> str:
    return POWERSHELL if (os_name or os.name) == "nt" else POSIX


def resolved_launcher_path(cli: str = "coordinator-invoke") -> str:
    """The absolute POSIX-style path of ``cli`` in the settings-home bin on this host (one env read, no scan)."""
    home = os.environ.get("COORDINATOR_SETTINGS_HOME") or default_settings_home(Path.home())
    return (Path(home) / "bin" / cli).as_posix()


_DELIVERED_HOME = re.compile(_SETTINGS_HOME.pattern.replace(r"\$", r"\\?\$"))
_PLAIN_PATH = re.compile(r"[A-Za-z0-9 _./:+@%=~-]+")


def bind_settings_home(text: str) -> str:
    """``text`` with every settings-home expansion replaced by this host's own path.

    For delivered text only: a consumer repo's guard cannot expand ``${VAR:-default}`` and refuses the command,
    while composed text stays portable; the file written for this host already names its interpreter by path. ``text`` is a prompt body or script
    source, where a template literal spells the ``$`` as ``\\$``. A path holding a character that a quote, a
    template literal or a shell would read keeps the expansion.
    """
    home = settings_home_selection().root.as_posix()
    if not _PLAIN_PATH.fullmatch(home):
        return text
    return _DELIVERED_HOME.sub(lambda _m: home, text)


def _host_launcher() -> re.Pattern[str]:
    """The quoted launcher spelling ``bind_settings_home`` leaves on this host."""
    home = re.escape(settings_home_selection().root.as_posix())
    return re.compile(rf'"{home}/bin/([A-Za-z0-9._-]+|<[A-Za-z0-9._-]+>)"')


def render_invoke_for_shell(prompt: str, shell: str, bin_dir: Path | None = None) -> str:
    """Rewrite every launcher spelling in ``prompt`` for ``shell``.

    POSIX is returned unchanged. PowerShell becomes the bare command name.
    Grok becomes the absolute settings-home launcher: its allow rules do not
    expand ``${COORDINATOR_SETTINGS_HOME:-$HOME/...}``.
    """
    if shell in (GROK, CLAUDE):
        root = bin_dir if bin_dir is not None else Path(
            os.environ.get("COORDINATOR_SETTINGS_HOME") or default_settings_home(Path.home())
        ) / "bin"
        root = Path(root)

        def _absolute_launcher(match: re.Match[str]) -> str:
            return shlex.quote((root / match.group(1)).as_posix())

        rewritten = _host_launcher().sub(_absolute_launcher, _LAUNCHER.sub(_absolute_launcher, prompt))
        # A bare expansion (ls of the settings home, no /bin/<cli>) still has to
        # be absolute: Grok allow rules do not expand either spelling.
        rewritten = _SETTINGS_HOME.sub(root.parent.as_posix(), rewritten)
        if shell == CLAUDE:
            # Claude Code's permission check refuses `${...}` and a chained operation, so every command
            # the worker copies names one plain absolute launcher.
            launcher = shlex.quote((root / "coordinator-invoke").as_posix())
            rewritten = _BARE_INVOKE.sub(lambda _m: launcher, rewritten)
        return rewritten
    if shell != POWERSHELL:
        return prompt
    return _host_launcher().sub(r"\1", _LAUNCHER.sub(r"\1", prompt))
