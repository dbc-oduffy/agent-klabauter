"""Registered-band argument builder and one-shot corrected retry for the prior-art prevet's project_semantic_search calls.

Pure functions: the caller supplies the registry reader and the call; nothing here touches a server,
a path or a shell. `python -m coordinator_core.ops.dispatch_emit.semantic_search_prevet --self-check`
replays the recorded refusal shapes.
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

TOOL = "project_semantic_search"
# Keys that scope a call to one repo; a server refuses them beside `bands`.
REPO_KEYS = ("repo", "project_root")
INPUT_INVALID = "input_invalid"

#: The agent-facing statement of build_args/call_with_one_retry; the grind pre-vet prompt carries it verbatim.
PREVET_SEARCH_RULE = (
    "A project_semantic_search call names only bands project_rag_instructions lists as registered, and never "
    "repo beside bands; an input_invalid reply is your malformed call: fix the args and retry once, then keep, "
    "never escalate."
)


def parse_registered_bands(payload: Any) -> tuple[str, ...]:
    """Band names from a project_rag_instructions or project_band_enumerate payload (list, or mapping with `bands`)."""
    items = payload.get("bands", ()) if isinstance(payload, Mapping) else payload
    if isinstance(items, Mapping):
        items = list(items)
    out: list[str] = []
    for item in items or ():
        name = item if isinstance(item, str) else (item.get("band") or item.get("name")) if isinstance(item, Mapping) else None
        if isinstance(name, str) and name and name not in out:
            out.append(name)
    return tuple(out)


class BandRegistry:
    """Reads the server's registered bands at most once per run."""

    def __init__(self, reader: Callable[[], Any]) -> None:
        self._reader = reader
        self._bands: tuple[str, ...] | None = None
        self.reads = 0

    def bands(self) -> tuple[str, ...]:
        if self._bands is None:
            self.reads += 1
            self._bands = parse_registered_bands(self._reader())
        return self._bands


def build_args(
    registered: Iterable[str],
    query: str,
    requested: Iterable[str] | None = None,
    repo: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Args naming only registered bands; `repo` is sent only when no band is. `requested=None` means every registered band."""
    reg = tuple(registered)
    wanted = reg if requested is None else tuple(dict.fromkeys(b for b in requested if b in reg))
    args: dict[str, Any] = {k: v for k, v in extra.items() if k not in REPO_KEYS and k != "bands"}
    args["query"] = query
    if wanted:
        args["bands"] = list(wanted)
    elif repo:
        args["repo"] = repo
    return args


@dataclass(frozen=True)
class PrevetDefect:
    """A recorded prevet defect: the refused args, the server's message, and the corrected args."""

    reason: str
    original: dict[str, Any]
    corrected: dict[str, Any]
    retried: bool = True


def is_input_invalid(reply: Any) -> bool:
    if isinstance(reply, Mapping):
        marks = (reply.get(k) for k in ("error", "code", "status", "kind"))
        return any(isinstance(m, str) and INPUT_INVALID in m.lower() for m in marks)
    return isinstance(reply, str) and INPUT_INVALID in reply.lower()


def _message(reply: Any) -> str:
    if isinstance(reply, Mapping):
        return " ".join(str(v) for v in reply.values() if isinstance(v, str))
    return str(reply)


def correct_args(args: Mapping[str, Any], reply: Any, registered: Iterable[str]) -> dict[str, Any]:
    """Corrected args after an input_invalid reply: bands the reply names are dropped, then the builder rules re-apply."""
    text = _message(reply)
    bands = [b for b in args.get("bands") or () if not re.search(rf"(?<![\w-]){re.escape(b)}(?![\w-])", text)]
    extra = {k: v for k, v in args.items() if k not in ("query", "bands", *REPO_KEYS)}
    repo = next((args[k] for k in REPO_KEYS if args.get(k)), None)
    return build_args(registered, str(args.get("query", "")), bands or None if "bands" in args else [], repo, **extra)


def call_with_one_retry(
    call: Callable[[dict[str, Any]], Any],
    args: dict[str, Any],
    registered: Iterable[str],
    record: Callable[[PrevetDefect], None],
) -> Any:
    """Send `args`; on an input_invalid reply record a prevet defect and send corrected args once. Never escalates."""
    reg = tuple(registered)
    reply = call(args)
    if not is_input_invalid(reply):
        return reply
    corrected = correct_args(args, reply, reg)
    if corrected == args:
        record(PrevetDefect(_message(reply), dict(args), corrected, retried=False))
        return reply
    record(PrevetDefect(_message(reply), dict(args), corrected))
    return call(corrected)


# Recorded refusals (player-preview 188, run ef7888, fire 4ed38b0d).
RECORDED_REFUSALS: tuple[tuple[str, dict[str, Any], dict[str, Any]], ...] = (
    (
        "repo cannot be combined with bands",
        {"query": "prior art", "repo": "agent-klabauter", "bands": ["code"]},
        {"error": "input_invalid", "message": "repo cannot be combined with bands"},
    ),
    (
        "bands wikis/decisions/lessons not registered",
        {"query": "prior art", "bands": ["wikis", "decisions", "lessons", "code"]},
        {"error": "input_invalid", "message": "bands wikis, decisions, lessons are not registered"},
    ),
)
SELF_CHECK_REGISTERED = ("code", "docs")


def self_check() -> list[dict[str, Any]]:
    """Replay each recorded refusal; return one result row per shape. Raises AssertionError on a violation."""
    rows = []
    for name, args, reply in RECORDED_REFUSALS:
        sent: list[dict[str, Any]] = []
        defects: list[PrevetDefect] = []

        def call(a: dict[str, Any], _n=[0]) -> Any:
            sent.append(a)
            _n[0] += 1
            return reply if _n[0] == 1 else {"ok": True}

        call_with_one_retry(call, args, SELF_CHECK_REGISTERED, defects.append)
        corrected = sent[-1]
        assert len(sent) == 2 and len(defects) == 1, name
        assert set(corrected.get("bands", ())) <= set(SELF_CHECK_REGISTERED), name
        assert not (corrected.get("bands") and any(k in corrected for k in REPO_KEYS)), name
        rows.append({"refusal": name, "corrected_args": corrected, "defects": len(defects), "escalated": False})
    return rows


def main(argv: list[str]) -> int:
    if argv != ["--self-check"]:
        print("usage: python -m coordinator_core.ops.dispatch_emit.semantic_search_prevet --self-check", file=sys.stderr)
        return 2
    for row in self_check():
        print(json.dumps(row, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
