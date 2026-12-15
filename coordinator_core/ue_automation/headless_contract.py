"""Headless UE automation contract: argv, report schema v1, exit codes, entry resolve.

Example-Game-Repo owns the entry point. This module builds its argv and reads its report.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import NamedTuple, Optional, Sequence, Union

from coordinator_core.bash_guards.guard_subagent_heavy_ue_launch import _base, _segments

HEADLESS_ENTRY_KEY = "ue_automation.headless_entry"
REPORT_SCHEMA_VERSION = 1
STATUS_PASS = "pass"
STATUS_FAIL = "fail"
STATUS_INFRA = "test_infra_failure"
_EDITOR_HEADS = frozenset({"unrealeditor", "unrealeditor-cmd"})
_RESULTS = frozenset({"pass", "fail", "skip"})
_AUTOMATION_COMMANDS = ("Automation RunTests", "Automation RunTest")

Tokens = Union[str, Sequence[str]]


class UeHeadlessEntryUnset(RuntimeError):
    """Typed refusal: settings-home key ``ue_automation.headless_entry`` is unset."""

    def __init__(self) -> None:
        super().__init__(f"{HEADLESS_ENTRY_KEY} is unset")


class UeTarget(NamedTuple):
    """A ``ue:<uproject>::<filter>`` test target."""

    uproject: str
    filter: str


def _token_lists(tokens: Tokens) -> list[list[str]]:
    if isinstance(tokens, str):
        return _segments(tokens)
    if not tokens:
        return []
    return [list(tokens)]


def _flatten(tokens: Tokens) -> list[str]:
    out: list[str] = []
    for seg in _token_lists(tokens):
        out.extend(seg)
    return out


def _exec_text(token: str) -> Optional[str]:
    if token.startswith("-ExecCmds="):
        return token.split("=", 1)[1]
    return None


def _automation_exec(text: str) -> bool:
    for part in text.split(";"):
        cmd = part.strip()
        for spelling in _AUTOMATION_COMMANDS:
            if cmd == spelling or cmd.startswith(spelling + " "):
                return True
    return False


def _has_automation_marker(flat: list[str]) -> bool:
    for index, token in enumerate(flat):
        if token.lower() == "-run=automation":
            return True
        if token == "-run" and index + 1 < len(flat) and flat[index + 1].lower() == "automation":
            return True
        payload = _exec_text(token)
        if token == "-ExecCmds" and index + 1 < len(flat):
            payload = flat[index + 1]
        if payload is not None and _automation_exec(payload):
            return True
    return False


def _same_entry(token: str, entry: str) -> bool:
    left, right = token.replace("\\", "/"), entry.replace("\\", "/")
    if os.name == "nt":
        return left.casefold() == right.casefold()
    return left == right


def _head_is_entry(head: str, entry: Optional[str]) -> bool:
    if not entry:
        return False
    if _same_entry(head, entry):
        return True
    entry_base = _base(entry)
    bare = "/" not in entry.replace("\\", "/")
    return bool(bare and entry_base and _base(head) == entry_base)


def is_automation_launch(tokens: Tokens, entry: Optional[str] = None) -> bool:
    """True for an UnrealEditor or UnrealEditor-Cmd automation launch, or the example-game-repo entry.

    An editor head counts when an ``Automation RunTests`` or ``Automation RunTest`` ExecCmds
    value is present, or ``-run=automation``. The configured example-game-repo ``entry`` counts on its own.
    """
    for seg in _token_lists(tokens):
        if not seg:
            continue
        head = seg[0]
        editor = _base(head) in _EDITOR_HEADS
        if _head_is_entry(head, entry):
            return True
        if editor and _has_automation_marker(seg):
            return True
    return False


def has_nullrhi(tokens: Tokens) -> bool:
    """True when ``-nullrhi`` is a token (case-insensitive)."""
    return any(token.casefold() == "-nullrhi" for token in _flatten(tokens))


def render_reason(tokens: Tokens) -> Optional[str]:
    """The non-empty argument of ``--render-reason``, or None.

    That two-token spelling is the only one this contract accepts.
    """
    flat = _flatten(tokens)
    for index, token in enumerate(flat):
        if token != "--render-reason":
            continue
        if index + 1 >= len(flat):
            return None
        text = flat[index + 1].strip()
        return text or None
    return None


def parse_ue_target(target: str) -> UeTarget:
    """Parse ``ue:<uproject>::<filter>`` into uproject and filter."""
    prefix = "ue:"
    if not isinstance(target, str) or not target.startswith(prefix) or "::" not in target[len(prefix):]:
        raise ValueError("ue target must be ue:<uproject>::<filter>")
    uproject, _, test_filter = target[len(prefix):].partition("::")
    uproject, test_filter = uproject.strip(), test_filter.strip()
    if not uproject or not test_filter:
        raise ValueError("ue target must be ue:<uproject>::<filter>")
    return UeTarget(uproject, test_filter)


def _reason_text(render_reason_value: Optional[str]) -> Optional[str]:
    if not isinstance(render_reason_value, str):
        return None
    text = render_reason_value.strip()
    return text or None


def build_headless_argv(
    entry: str,
    uproject: str,
    test_filter: str,
    report_path: Union[str, Path],
    render_reason: Optional[str] = None,
) -> list[str]:
    """Argv for the example-game-repo entry. ``-nullrhi`` unless ``render_reason`` is non-empty."""
    argv = [
        str(entry),
        str(uproject),
        "--filter",
        str(test_filter),
        "--report",
        str(report_path),
        "-unattended",
    ]
    reason = _reason_text(render_reason)
    if reason:
        argv.extend(["--render-reason", reason])
    else:
        argv.append("-nullrhi")
    return argv


def _infra(guard: Optional[dict] = None) -> dict:
    return {
        "status": STATUS_INFRA,
        "tests_run": 0,
        "tests_failed": 0,
        "failing": [],
        "rhi": None,
        "render_reason": None,
        "log_path": None,
        "guard": guard if guard is not None else {"refused": False, "reason": None},
    }


def _load_report(report_path: Union[str, Path]) -> Optional[dict]:
    try:
        data = json.loads(Path(report_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, UnicodeError):
        return None
    return data if isinstance(data, dict) else None


def _valid_guard(value: object) -> Optional[dict]:
    if not isinstance(value, dict):
        return None
    refused = value.get("refused")
    reason = value.get("reason")
    if type(refused) is not bool:
        return None
    if reason is not None and not isinstance(reason, str):
        return None
    return {"refused": refused, "reason": reason}


def _valid_tests(value: object) -> Optional[list[dict]]:
    if not isinstance(value, list):
        return None
    tests: list[dict] = []
    for item in value:
        if not isinstance(item, dict):
            return None
        name, result, duration = item.get("name"), item.get("result"), item.get("duration_s")
        if not isinstance(name, str) or not name or result not in _RESULTS:
            return None
        if type(duration) not in (int, float):
            return None
        tests.append({"name": name, "result": result, "duration_s": duration})
    return tests


def _valid_body(data: dict) -> Optional[dict]:
    if type(data.get("schema_version")) is not int or data.get("schema_version") != REPORT_SCHEMA_VERSION:
        return None
    uproject, test_filter = data.get("uproject"), data.get("filter")
    if not isinstance(uproject, str) or not uproject or not isinstance(test_filter, str) or not test_filter:
        return None
    rhi, reason = data.get("rhi"), data.get("render_reason")
    if rhi == "null":
        if reason is not None:
            return None
    elif rhi == "gpu":
        if not isinstance(reason, str) or not reason.strip():
            return None
    else:
        return None
    log_path = data.get("log_path")
    if not isinstance(log_path, str) or not log_path:
        return None
    guard = _valid_guard(data.get("guard"))
    tests = _valid_tests(data.get("tests"))
    if guard is None or tests is None:
        return None
    failing = [item["name"] for item in tests if item["result"] == "fail"]
    return {
        "tests_run": len(tests),
        "tests_failed": len(failing),
        "failing": failing,
        "rhi": rhi,
        "render_reason": None if reason is None else reason.strip(),
        "log_path": log_path,
        "guard": guard,
    }


def parse_report(report_path: Union[str, Path], exit_code: int) -> dict:
    """Map a schema_version 1 report and the entry's exit code to a leg status.

    Exit 0 with no failing test is ``pass``. Exit 1 with at least one failure is ``fail``.
    Exit 2, a missing or unparseable report, ``schema_version`` other than 1, or an exit code
    that disagrees with the results is ``test_infra_failure``.
    """
    data = _load_report(report_path)
    if data is None or type(exit_code) is not int:
        return _infra()
    body = _valid_body(data)
    if body is None:
        return _infra()
    if exit_code == 2:
        return {"status": STATUS_INFRA, **body}
    if exit_code == 0 and body["tests_failed"] == 0:
        return {"status": STATUS_PASS, **body}
    if exit_code == 1 and body["tests_failed"] > 0:
        return {"status": STATUS_FAIL, **body}
    return {"status": STATUS_INFRA, **body}


def _lookup_entry(settings: object) -> Optional[str]:
    if not isinstance(settings, dict):
        return None
    flat = settings.get(HEADLESS_ENTRY_KEY)
    if isinstance(flat, str) and flat.strip():
        return flat.strip()
    node: object = settings
    for part in HEADLESS_ENTRY_KEY.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    if isinstance(node, str) and node.strip():
        return node.strip()
    return None


def resolve_entry_point(settings: object) -> str:
    """Return settings-home key ``ue_automation.headless_entry``.

    Raises ``UeHeadlessEntryUnset`` when the key is missing or blank.
    """
    entry = _lookup_entry(settings)
    if entry is None:
        raise UeHeadlessEntryUnset()
    return entry
