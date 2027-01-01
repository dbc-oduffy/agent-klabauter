"""Acceptance gate: which plan rows name a test command, and demotion of met rows whose command is red.

Pure predicates, no spawn. `acceptance_test_command_rows` runs at compose time (Python reads the spine);
`demote_red` runs in the composed script, so it ships a JS twin (`DEMOTE_RED_JS`) that ask_compose
emits. A result without an integer exit is red: an agent that skipped the command cannot leave a row met.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from typing import Any, Iterable, Mapping, Optional

from coordinator_core.ops.dispatch_emit import objective_check
from coordinator_core.ops.dispatch_emit.clean_overlay_verify import (
    EXPORT_INFRA_LINE,
    HALTED_STAGE,
    ORPHAN_STAGE,
    OVERLAY_STAGE,
)
from coordinator_core.ops.dispatch_emit.prompt_pointer import strip_glued_pointers

__all__ = [
    "DEMOTE_RED_JS",
    "EM_RECEIPT_PREFIX",
    "em_receipt_credits",
    "parse_em_receipt",
    "FLUSH_FAILURE_EXIT",
    "INFRA_STAGES",
    "TAIL_CHARS",
    "TEST_INFRA_ITEM_KEY",
    "acceptance_stage",
    "acceptance_test_command_rows",
    "demote_red",
]

TEST_INFRA_ITEM_KEY = "test_infra"
FLUSH_FAILURE_EXIT = 120  # invariant: a member of retest_targeted.INFRA_EXITS (test-pinned)
EXPORT_RUN_FAILURE_EXIT = 2
INFRA_STAGES = ("export", "launch", OVERLAY_STAGE, HALTED_STAGE, ORPHAN_STAGE)
TAIL_CHARS = 800
_INFRA_LINE_RE = re.compile(rf"^{re.escape(EXPORT_INFRA_LINE)} \[({'|'.join(INFRA_STAGES)})\]:", re.MULTILINE)

_RUNNER_HEADS = ("python", "python3", "py")


def _written_argv(command: str) -> Optional[list]:
    """`objective_check._argv_for(command)` with argv[0] restored to the token as written."""
    argv = objective_check._argv_for(command)
    if not argv:
        return None
    match = objective_check._BACKTICK_RE.search(command)
    try:
        written = shlex.split(match.group(1) if match else command)
    except ValueError:
        return None
    if written:
        argv[0] = written[0]
    return argv


_VALUE_OPTIONS = frozenset({
    "-k", "-m", "-p", "-c", "-o", "-n", "-W", "-r", "--maxfail", "--tb", "--rootdir", "--junitxml",
    "--durations", "--deselect", "--ignore", "--ignore-glob", "--import-mode", "--basetemp",
    "--confcutdir", "--color", "--log-level", "--override-ini", "--capture", "--lf-nodeids",
})


def _is_test_target(token: str) -> bool:
    return (
        "/" in token or "\\" in token or "::" in token or token.split("::", 1)[0].endswith(".py")
        or os.path.exists(token)
    )


def _runner_prefix_len(argv: list) -> int:
    return 3 if argv[1:3] == ["-m", "pytest"] else 1


def _strip_trailing_prose(argv: list) -> list:
    """Keep the runner, options (with values) and test targets; cut at the first other token."""
    keep = _runner_prefix_len(argv)
    out = list(argv[:keep])
    expect_value = False
    for token in argv[keep:]:
        if expect_value:
            expect_value = False
        elif token.startswith("-") and len(token) > 1:
            expect_value = token in _VALUE_OPTIONS
        elif not _is_test_target(token):
            break
        out.append(token)
    return out


def _names_test_runner(argv: list) -> bool:
    head = argv[0].replace("\\", "/").rsplit("/", 1)[-1]
    if head in ("pytest", "pytest.exe"):
        return True
    return head.removesuffix(".exe") in _RUNNER_HEADS and argv[1:3] == ["-m", "pytest"]


def acceptance_test_command_rows(rows: Iterable[Mapping[str, Any]]) -> list:
    """`[(row_id, register_rows, argv)]` for each spine row whose `acceptance:` names pytest or
    `python -m pytest`; prose acceptance is skipped. argv[0] stays as written and trailing prose
    (an `exits <n>` clause or any words after the last option or target) is removed; a backticked
    command is taken as written."""
    out = []
    for row in rows:
        acceptance = row.get("acceptance") if isinstance(row, Mapping) else None
        if not isinstance(acceptance, str) or not acceptance.strip():
            continue
        acceptance = strip_glued_pointers(acceptance)
        argv = _written_argv(acceptance)
        if not argv:
            continue
        if not argv or not _names_test_runner(argv):
            continue
        if not objective_check._BACKTICK_RE.search(acceptance):
            argv = _strip_trailing_prose(argv)
        regs = row.get("register_rows")
        out.append((str(row.get("id")), [str(r) for r in regs] if isinstance(regs, list) else [], argv))
    return out


def _exit_of(result: Mapping[str, Any]) -> Optional[int]:
    code = result.get("exit")
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def _tail_of(result: Mapping[str, Any]) -> str:
    """The result's `tail` as text, CRLF normalised; "" when absent."""
    tail = result.get("tail")
    return "" if tail is None else str(tail).replace("\r\n", "\n")


def acceptance_stage(result: Mapping[str, Any]) -> str:
    """`export` or `launch` only when the exit is the integer 2 and a tail line starts with
    `EXPORT_INFRA_LINE [<stage>]:`; every other result is `test`. Never reads a `stage` key."""
    if _exit_of(result) != EXPORT_RUN_FAILURE_EXIT:
        return "test"
    match = _INFRA_LINE_RE.search(_tail_of(result))
    return match.group(1) if match else "test"


def _bounded_tail(result: Mapping[str, Any]) -> str:
    tail = _tail_of(result)
    return f" -- {tail[-TAIL_CHARS:]}" if tail else ""


_EM_DISCHARGE_HINT = ' (EM: append evidence "acceptance-receipt: exit=<n> command=<command>")'


def demote_red(verdicts: list, results: list) -> list:
    """A copy of `verdicts` where every `met` item named in a red result's `register_rows` becomes
    `not_met` with `remaining: ["acceptance exit <n>: <command>"]`, ` -- <tail>` appended when the
    result carries a `tail` (its last TAIL_CHARS). A result is `{row_id, register_rows, command,
    exit, tail?}`; red is any exit that is not the integer 0 (`<n>` reads `unreported` when absent or
    non-integer). An integer exit of FLUSH_FAILURE_EXIT, or a result whose `acceptance_stage` is in
    INFRA_STAGES, is not red: the met item keeps its status, gains `test_infra: true` and an
    `acceptance infra exit <n>: <command>` (`acceptance <stage> infra exit <n>: ...` for a stage)
    entry in `test_infra_detail`, unless another result for the item is red (red wins)."""
    red = []
    infra = []
    for result in results:
        if not isinstance(result, Mapping):
            continue
        code = _exit_of(result)
        if code == 0:
            continue
        regs = result.get("register_rows")
        regs = regs if isinstance(regs, list) else []
        if code == FLUSH_FAILURE_EXIT:
            infra.append((regs, f"acceptance infra exit {code}: {result.get('command')}"))
            continue
        stage = acceptance_stage(result)
        if stage in INFRA_STAGES:
            infra.append((regs, f"acceptance {stage} infra exit {code}: {result.get('command')}{_bounded_tail(result)}"))
            continue
        shown = "unreported" if code is None else str(code)
        hint = _EM_DISCHARGE_HINT if code is None else ""
        red.append((regs, f"acceptance exit {shown}: {result.get('command')}{hint}{_bounded_tail(result)}"))
    out = []
    for item in verdicts:
        if isinstance(item, Mapping) and item.get("status") == "met":
            demoted = False
            for regs, message in red:
                if item.get("id") in regs:
                    item = {**item, "status": "not_met", "remaining": [message]}
                    demoted = True
                    break
            if not demoted:
                details = [m for regs, m in infra if item.get("id") in regs]
                if details:
                    prior = item.get("test_infra_detail")
                    item = {
                        **item,
                        TEST_INFRA_ITEM_KEY: True,
                        "test_infra_detail": (prior if isinstance(prior, list) else []) + details,
                    }
        out.append(item)
    return out


EM_RECEIPT_PREFIX = "acceptance-receipt:"
_EM_RECEIPT_RE = re.compile(re.escape(EM_RECEIPT_PREFIX) + r"[ \t]*exit=(-?\d+)[ \t]+command=(\S.*)", re.DOTALL)


def parse_em_receipt(text: Any) -> Optional[dict]:
    """`{exit, command}` for the one-line `acceptance-receipt: exit=<n> command=<command verbatim>`
    form; None for any other text (free-text evidence is never a receipt)."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if "\n" in stripped:
        return None
    match = _EM_RECEIPT_RE.fullmatch(stripped)
    if not match:
        return None
    return {"exit": int(match.group(1)), "command": match.group(2).strip()}


_QUIET_FLAGS = frozenset({"-q", "--quiet"})


def _normalised(command: Any) -> str:
    """The command with whitespace collapsed, one leading `with-suite-mutex` token and any bare
    `-q`/`--quiet` dropped: the two forms that change neither which tests run nor the exit."""
    if not isinstance(command, str):
        return ""
    tokens = strip_glued_pointers(command).split()
    if tokens and tokens[0] == "with-suite-mutex":
        tokens = tokens[1:]
    return " ".join(t for t in tokens if t not in _QUIET_FLAGS)


def em_receipt_credits(rows: Iterable[Mapping[str, Any]], evidence: Mapping[str, Any], last_write_at: Any) -> dict:
    """`{row_id: {exit: 0, recorded_at, command}}` for each row `{row_id, command}` whose `evidence`
    entries (`{row_id: [{recorded_at, text}]}`) hold a receipt with exit 0, the row's command
    (whitespace-normalised) and a `recorded_at` strictly after `last_write_at` (datetime or ISO text,
    compared as aware datetimes). A missing or unparsable `last_write_at` credits nothing. The newest
    qualifying receipt wins."""
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import _parse_aware

    floor = last_write_at if hasattr(last_write_at, "tzinfo") else _parse_aware(last_write_at)
    if floor is None or floor.tzinfo is None or not isinstance(evidence, Mapping):
        return {}
    credits: dict = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        row_id = row.get("row_id")
        wanted = _normalised(row.get("command"))
        entries = evidence.get(row_id)
        if not wanted or not isinstance(entries, list):
            continue
        best = None
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            receipt = parse_em_receipt(entry.get("text"))
            moment = _parse_aware(entry.get("recorded_at"))
            if receipt is None or moment is None or receipt["exit"] != 0 or moment <= floor:
                continue
            if _normalised(receipt["command"]) != wanted:
                continue
            if best is None or moment > best[0]:
                best = (moment, entry.get("recorded_at"), receipt["command"])
        if best is not None:
            credits[row_id] = {"exit": 0, "recorded_at": best[1], "command": best[2]}
    return credits


_ACCEPT_HELPERS_JS = """\
const _creditEmReceipts = (results, credits) => (results ?? []).map((r) => {
  if (!r || typeof r !== 'object' || Number.isInteger(r.exit) || !credits || typeof credits !== 'object') return r;
  if (!Object.prototype.hasOwnProperty.call(credits, r.row_id)) return r;
  const c = credits[r.row_id];
  if (!c || c.exit !== 0) return r;
  return { ...r, exit: 0, em_receipt: { recorded_at: c.recorded_at, command: c.command }, tail: 'credited EM receipt recorded ' + c.recorded_at };
});
const _acceptTail = (r) => (r.tail == null ? '' : String(r.tail).replace(/\\r\\n/g, '\\n'));
const _acceptStage = (r) => {
  if (!r || typeof r !== 'object' || !Number.isInteger(r.exit) || r.exit !== %(run_exit)s) return 'test';
  const m = new RegExp('^' + %(infra_line)s + ' \\\\[(' + %(stages)s.join('|') + ')\\\\]:', 'm').exec(_acceptTail(r));
  return m ? m[1] : 'test';
};
const _acceptBoundedTail = (r) => {
  const t = _acceptTail(r);
  return t ? ' -- ' + t.slice(-%(tail_chars)s) : '';
};
""" % {
    "run_exit": json.dumps(EXPORT_RUN_FAILURE_EXIT),
    "infra_line": json.dumps(EXPORT_INFRA_LINE),
    "stages": json.dumps(list(INFRA_STAGES)),
    "tail_chars": json.dumps(TAIL_CHARS),
}

# trap: the helpers are emitted twice, top level (for `_acceptStage` callers) and inside `_demoteRed`, because
# the ledger tests slice `_demoteRed` out of the emitted script alone and it must run without its siblings.
DEMOTE_RED_JS = _ACCEPT_HELPERS_JS + """\
const _demoteRed = (verdicts, results) => {
""" + "".join(f"  {line}\n" for line in _ACCEPT_HELPERS_JS.splitlines()) + """\
  const red = [];
  const infra = [];
  for (const r of results ?? []) {
    if (!r || typeof r !== 'object') continue;
    const ok = Number.isInteger(r.exit);
    if (ok && r.exit === 0) continue;
    const regs = Array.isArray(r.register_rows) ? r.register_rows : [];
    if (ok && r.exit === %(infra_exit)s) {
      infra.push([regs, 'acceptance infra exit ' + String(r.exit) + ': ' + String(r.command)]);
      continue;
    }
    const stage = _acceptStage(r);
    if (%(stages)s.includes(stage)) {
      infra.push([regs, 'acceptance ' + stage + ' infra exit ' + String(r.exit) + ': ' + String(r.command) + _acceptBoundedTail(r)]);
      continue;
    }
    red.push([regs, 'acceptance exit ' + (ok ? String(r.exit) : 'unreported') + ': ' + String(r.command) + (ok ? '' : ' (EM: append evidence "acceptance-receipt: exit=<n> command=<command>")') + _acceptBoundedTail(r)]);
  }
  return (verdicts ?? []).map((item) => {
    if (item && typeof item === 'object' && item.status === 'met') {
      for (const [regs, message] of red) {
        if (regs.includes(item.id)) return { ...item, status: 'not_met', remaining: [message] };
      }
      const details = infra.filter(([regs]) => regs.includes(item.id)).map(([, message]) => message);
      if (details.length) {
        const prior = Array.isArray(item.test_infra_detail) ? item.test_infra_detail : [];
        return { ...item, %(infra_key)s: true, test_infra_detail: prior.concat(details) };
      }
    }
    return item;
  });
};
""" % {
    "infra_exit": json.dumps(FLUSH_FAILURE_EXIT),
    "infra_key": TEST_INFRA_ITEM_KEY,
    "stages": json.dumps(list(INFRA_STAGES)),
}
