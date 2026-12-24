#!/usr/bin/env python3
"""Codex lifecycle bridge: one stdlib round trip to the warm engine's external_session.handle op.

Imports no coordinator_core module and spawns no server. Any miss prints a typed
`{"systemMessage": "<hook>: degraded: <ExcType>: <detail>"}` advisory and a stderr line and exits 0, so a Codex turn is never blocked. The endpoint and token derivation below mirror
`coordinator_core.warm.election` / `skew.compute_client_token` (pipe on Windows, unix socket elsewhere) and must
change with them.
"""
from __future__ import annotations

import calendar
import hashlib
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    from collections.abc import Callable

EVENTS = ('SessionStart', 'SessionEnd', 'SubagentStart', 'UserPromptSubmit', 'PostToolUse',
          'Stop', 'SubagentStop', 'PreCompact', 'PostCompact')
OP = 'external_session.handle'
HOOK = 'coordinator-external-session'
DEADLINE_SECS = 1.5
_BUSY_RETRY_SECS = 0.4
# invariant: mirrors client.ENGINE_TOKEN_SKEW, skew.TOKEN_DERIVATION_* and skew.TOKEN_SKEW_REMEDY (this bridge imports no coordinator_core module).
ENGINE_TOKEN_SKEW = -32011
DERIVATION_SOURCE_HEAD = '_engine_source_head'
DERIVATION_LEGACY_STAMP = '_engine_stamp'
TOKEN_SKEW_REMEDY = 're-run the door/forwarder install so the bridge and server come from one build'


class Classified(Exception):
    """A degrade whose str() is its own `<class>: <detail>` text: `token-skew`, `token-skew (stale-bridge)`, `service-absent` or `late-response`."""


def _user_sid() -> str:
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.argtypes = []
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    htoken = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(htoken)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD(0)
        advapi32.GetTokenInformation(htoken, 1, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(htoken, 1, buf, size.value, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        text = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return text.value or ''
        finally:
            kernel32.LocalFree(text)
    finally:
        kernel32.CloseHandle(htoken)


def _installed_record() -> 'Path | None':
    # invariant: mirrors client._cli_installed_record: None where _settings_home.settings_home() raises
    # ValueError, nothing stripped. This file is installed without coordinator/lib, so it imports nothing.
    try:
        claude_home = os.environ.get('CLAUDE_HOME', '')
        if claude_home:
            trimmed = claude_home.rstrip('/\\')
            leaf = trimmed[max(trimmed.rfind('/'), trimmed.rfind('\\')) + 1:]
            refused = leaf.casefold() == '.claude' or not Path(claude_home).root
            base = None if refused else Path(claude_home)
        else:
            base = Path.home()
        override = os.environ.get('COORDINATOR_SETTINGS_HOME', '')
        if override:
            home = Path(override)
            if not home.root:
                return None
            if base is not None:
                legacy = base / '.coordinator-claude-settings'
                stale = os.path.normcase(os.path.normpath(override)) == os.path.normcase(os.path.normpath(str(legacy)))
                if stale and (base / '.agent-coordinator-settings').exists():
                    home = base / '.agent-coordinator-settings'
        elif base is None:
            return None
        else:
            home = base / '.agent-coordinator-settings'
            if not home.exists() and (base / '.coordinator-claude-settings').exists():
                home = base / '.coordinator-claude-settings'
    except (OSError, ValueError, RuntimeError):
        return None
    return home / 'bin' / 'door.owner-sid.txt'


def _beside_record() -> 'Path | None':
    home = Path(os.path.abspath(__file__)).parent.parent
    if home.name.lower() not in ('.agent-coordinator-settings', '.coordinator-claude-settings'):
        return None
    return home / 'bin' / 'door.owner-sid.txt'


def _owner_sid(root: Path) -> str:
    # invariant: mirrors election.engine_owner_sid (installed record, then the one of the settings home this
    # file is installed in, then the checkout's, then the caller).
    for record in (_installed_record(), _beside_record(), root / 'coordinator_core' / 'warm' / 'door' / 'door.owner-sid.txt'):
        if record is None:
            continue
        try:
            with open(record, 'rb') as fh:
                raw = fh.read(4097)
        except OSError:
            continue
        text = raw.rstrip(b' \t\r\n')
        if len(raw) <= 4096 and 4 < len(text) < 256 and text.startswith(b'S-1-') and not text[4:].strip(b'0123456789-'):
            return text.decode('ascii')
    return _user_sid()


def _endpoint(root: Path, token: str) -> str:
    clone_hash = hashlib.sha1(str(root.resolve()).encode('utf-8')).hexdigest()[:16]
    if sys.platform == 'win32':
        return f'\\\\.\\pipe\\coordinator-core.{_owner_sid(root)}.{clone_hash}.{token}'
    base = os.environ.get('COORDINATOR_WARM_RUNTIME_BASE', '').strip() or os.environ.get('LOCALAPPDATA') or str(Path.home() / '.cache')
    return str(Path(base) / 'coordinator' / 'warm' / clone_hash / f'{token}.sock')


def _pipe_owner_trusted(owner: 'str | None', expected: 'str | None', own_sid) -> bool:
    # invariant: mirrors client._pipe_owner_trusted (engine owner, Administrators for an elevated engine, caller).
    if not owner:
        return False
    return owner in (expected, 'S-1-5-32-544') or owner == own_sid()


def _pipe_owner_sid(handle: int) -> 'str | None':
    # invariant: mirrors client._pipe_owner_sid.
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    advapi32.GetKernelObjectSecurity.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi32.GetSecurityDescriptorOwner.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL)]
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(512)
    size, defaulted = wintypes.DWORD(0), wintypes.BOOL()
    owner, text = ctypes.c_void_p(), wintypes.LPWSTR()
    if not advapi32.GetKernelObjectSecurity(handle, 1, buf, 512, ctypes.byref(size)):
        return None
    if not advapi32.GetSecurityDescriptorOwner(buf, ctypes.byref(owner), ctypes.byref(defaulted)) or not owner:
        return None
    if not advapi32.ConvertSidToStringSidW(owner, ctypes.byref(text)):
        return None
    try:
        return text.value
    finally:
        kernel32.LocalFree(text)


def _open_owned_pipe(endpoint: str) -> BinaryIO:
    """invariant: mirrors client._open_owned_pipe. Another account's pipe is FileNotFoundError (no engine); nothing is sent first."""
    import _winapi
    import errno
    import msvcrt

    # FILE_GENERIC_READ | FILE_WRITE_DATA | FILE_WRITE_ATTRIBUTES; SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION
    handle = _winapi.CreateFile(endpoint, 0x0012018B, 0, _winapi.NULL, _winapi.OPEN_EXISTING, 0x00110000, _winapi.NULL)
    try:
        prefix = '\\\\.\\pipe\\coordinator-core.'
        expected = endpoint[len(prefix):].split('.')[0] if endpoint.startswith(prefix) else None
        owner = _pipe_owner_sid(handle)
        if not _pipe_owner_trusted(owner, expected, _user_sid):
            raise FileNotFoundError(errno.ENOENT, f'pipe is owned by {owner}, not the engine owner', endpoint)
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
    except BaseException:
        _winapi.CloseHandle(handle)
        raise
    return os.fdopen(fd, 'r+b')


def _open(endpoint: str) -> BinaryIO:
    if sys.platform == 'win32':
        deadline = time.monotonic() + _BUSY_RETRY_SECS
        while True:
            try:
                return _open_owned_pipe(endpoint)
            except FileNotFoundError:
                raise
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
    import socket
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(0.25)
        sock.connect(endpoint)
        sock.settimeout(None)
        stream = sock.makefile('rwb')
    except BaseException:
        sock.close()
        raise
    sock.close()
    return stream


_TOKEN_RE = re.compile(r'[0-9a-f]{16}')


def _installed_at() -> float:
    """Epoch seconds this bridge copy was installed: the generation a server record must postdate to be newer than it."""
    try:
        return Path(__file__).stat().st_mtime
    except OSError:
        return float('inf')


def _server_generation(root: Path) -> 'tuple[str, float] | None':
    """(token, started epoch) the election record (`warm.json`) names as the current server, or None when it names nothing usable. Read only: never connects, never writes."""
    clone_hash = hashlib.sha1(str(root.resolve()).encode('utf-8')).hexdigest()[:16]
    base = os.environ.get('COORDINATOR_WARM_RUNTIME_BASE', '').strip() or os.environ.get('LOCALAPPDATA') or str(Path.home() / '.cache')
    try:
        record = json.loads((Path(base) / 'coordinator' / 'warm' / clone_hash / 'warm.json').read_text(encoding='utf-8'))
        name = str(record['pipe']).replace('\\', '/').rsplit('/', 1)[-1]
        token = name[:-len('.sock')] if name.endswith('.sock') else name.rsplit('.', 1)[-1]
        started = calendar.timegm(time.strptime(record['started_at'], '%Y-%m-%dT%H:%M:%SZ'))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return (token, float(started)) if _TOKEN_RE.fullmatch(token) else None


def _classify_connect_miss(root: Path, token: str, endpoint: str, exc: OSError) -> Classified:
    """invariant: decided from the election record alone, never by dialing another endpoint or replaying the event. A record naming a different generation that started after this bridge was installed is a stale bridge; anything else is an absent service."""
    server = _server_generation(root)
    if server is not None and server[0] != token and server[1] > _installed_at():
        core = root / 'coordinator_core'
        try:
            stamp = (core / '_engine_stamp').read_bytes()
        except OSError:
            stamp = b''
        legacy = hashlib.sha1(b'engine-stamp:' + stamp).hexdigest()[:16]
        derivation = DERIVATION_LEGACY_STAMP if server[0] == legacy else 'unknown'
        return Classified(f'token-skew (stale-bridge): bridge {token}({DERIVATION_SOURCE_HEAD}) vs server {server[0]}({derivation}); '
                          f'remedy: {TOKEN_SKEW_REMEDY}')
    return Classified(f'service-absent: no warm engine endpoint at {endpoint}: {exc}')


def _remote_skew(error: dict, token: str) -> Classified:
    data = error.get('data') if isinstance(error.get('data'), dict) else {}
    return Classified(
        f"token-skew: bridge {data.get('client_token', token)}({data.get('client_derivation', DERIVATION_SOURCE_HEAD)}) "
        f"vs server {data.get('server_token', '?')}({data.get('server_derivation', '?')}); "
        f"remedy: {data.get('remedy') or TOKEN_SKEW_REMEDY}")


def _round_trip(root: Path, request: dict) -> dict:
    # invariant: mirrors `skew.compute_client_token` -- the token hashes `_engine_source_head`, never `_engine_stamp`.
    core = root / 'coordinator_core'
    if not (core / '_engine_stamp').read_bytes():
        raise FileNotFoundError(f'unstamped engine root {root}')
    token = hashlib.sha1(b'engine-stamp:' + (core / '_engine_source_head').read_bytes()).hexdigest()[:16]
    request['_engine_token'] = token
    endpoint = _endpoint(root, token)
    try:
        fh = _open(endpoint)
    except OSError as exc:
        if isinstance(exc, (FileNotFoundError, ConnectionRefusedError)):
            raise _classify_connect_miss(root, token, endpoint, exc) from exc
        raise ConnectionError(f"cannot open warm engine endpoint {endpoint}: {exc}") from exc
    try:
        fh.write(json.dumps(request).encode('ascii') + b'\n')
        fh.flush()
        line = fh.readline()
    finally:
        try:
            fh.close()
        except OSError:
            pass
    if not line.strip():
        raise ValueError('warm engine closed without a response')
    return json.loads(line)


def _dial(root: Path, request: dict) -> 'dict | Exception':
    """The op's response, or an Exception describing the miss; bounded by DEADLINE_SECS."""
    box: dict = {}

    def run() -> None:
        try:
            box['value'] = _round_trip(root, request)
        except Exception as exc:  # noqa: BLE001 -- every dial failure is a miss
            box['value'] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(DEADLINE_SECS)
    return box.get('value', TimeoutError(f'no warm response within {DEADLINE_SECS}s'))


REFRESH_OP = 'codex_status.refresh'
REFRESH_EVENT = 'PostToolUse'
REFRESH_INTERVAL_SECS = 30.0
_REFRESH_MAX_THREADS = 256
_REFRESH_SENT: dict = {}  # (session_id, thread) -> monotonic send time, oldest first
_REFRESH_OUTSTANDING: list = []  # the one sender thread; alive until the engine answers or the dial fails
_clock = time.monotonic


def request_title_refresh(payload: dict, root_args: 'list[str]', on_miss: 'Callable[[BaseException, float], object] | None' = None) -> 'threading.Thread | None':
    """Ask the warm engine to refresh the thread title mid-turn, entirely off the caller's wait.

    At most one request per (session, thread) per REFRESH_INTERVAL_SECS, and one outstanding per process. A missed or refused request calls `on_miss(exc, elapsed_secs)` once. Returns the sender thread, or None when nothing was due. Single caller at a time."""
    session = payload.get('session_id')
    if not isinstance(session, str) or not session:
        return None
    if _REFRESH_OUTSTANDING and _REFRESH_OUTSTANDING[0].is_alive():
        return None
    key, now = (session, payload.get('agent_id') or session), _clock()
    last = _REFRESH_SENT.get(key)
    if last is not None and now - last < REFRESH_INTERVAL_SECS:
        return None
    _REFRESH_SENT.pop(key, None)
    if len(_REFRESH_SENT) >= _REFRESH_MAX_THREADS:
        del _REFRESH_SENT[next(iter(_REFRESH_SENT))]
    _REFRESH_SENT[key] = now
    fields = {name: payload[name] for name in ('session_id', 'cwd', 'transcript_path') if isinstance(payload.get(name), str)}
    sender = threading.Thread(target=_send_refresh, args=(fields, list(root_args), on_miss), daemon=True)
    _REFRESH_OUTSTANDING[:] = [sender]
    sender.start()
    return sender


def _send_refresh(fields: dict, root_args: 'list[str]', on_miss: 'Callable[[BaseException, float], object] | None') -> None:
    started = time.monotonic()
    box: dict = {}

    def dial() -> None:
        try:
            fields.setdefault('cwd', os.getcwd())
            request = {'jsonrpc': '2.0', 'id': 1, 'method': REFRESH_OP,
                       'params': {'event': REFRESH_EVENT, **fields}, '_origin_worktree': fields['cwd'],
                       '_caller': {'cwd': fields['cwd'], 'pid': os.getpid()},
                       '_dispatch_key': f'{os.getpid()}-1-{time.monotonic_ns()}'}
            response = _round_trip(_engine_root(root_args), request)
            result = response.get('result')
            if 'error' in response or not isinstance(result, dict) or result.get('accepted') is False:
                box['miss'] = RuntimeError(f'warm engine refused {REFRESH_OP}: {str(response.get("error", result))[:200]}')
        except BaseException as exc:  # noqa: BLE001 -- every failure is a miss
            box['miss'] = exc

    worker = threading.Thread(target=dial, daemon=True)
    worker.start()
    worker.join(DEADLINE_SECS)
    miss = TimeoutError(f'no warm response within {DEADLINE_SECS}s') if worker.is_alive() else box.get('miss')
    if miss is not None and on_miss is not None:
        try:
            on_miss(miss, time.monotonic() - started)
        except Exception:  # noqa: BLE001 -- reporting a miss never raises
            pass
    worker.join()


def _degrade_text(exc: BaseException) -> str:
    if isinstance(exc, Classified):
        return str(exc)
    if isinstance(exc, TimeoutError):
        return f'late-response: {exc}'
    return f'{type(exc).__name__}: {exc}'


def _engine_root(args: 'list[str]') -> Path:
    bin_dir = str(Path(__file__).resolve().parent)
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    from _unimatrix.hook_roots import effective_engine_root
    explicit = args[args.index('--engine-root') + 1] if '--engine-root' in args[:-1] else None
    return effective_engine_root(__file__, explicit)


_HELD_DRAIN: list = []


def held_response(payload: dict) -> tuple:
    """Return held context and its final-response receipt writer, if supported.

    invariant: the claim renames each spool row to `.claimed`; only claim.settle() after the answer is written makes it `.hooked`, which the router records as the delivery. A caller that cannot write the answer calls claim.release()."""
    if payload.get("agent_id") or payload.get("parent_session_id"):
        return '', None
    try:
        if not _HELD_DRAIN:
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                'unimatrix_codex_held_drain', Path(__file__).resolve().parent / 'unimatrix-codex-held-drain.py')
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _HELD_DRAIN.append(module)
        module = _HELD_DRAIN[0]
        if hasattr(module, 'drain_for_response'):
            return module.drain_for_response(payload)
        # trap: a settings home installed before codex_held_spool was published carries only held_context().
        text = module.drain(payload)[0] if hasattr(module, 'drain') else module.held_context(payload)
        return text, None
    except Exception:  # noqa: BLE001 -- the drain never breaks the hook
        return '', None


def settle_claim(claim) -> None:
    """Mark `claim`'s rows read once their answer is written; a no-op for None or a claim without settle(); never raises."""
    try:
        getattr(claim, 'settle', lambda: None)()
    except Exception:  # noqa: BLE001 -- settling never breaks a hook
        pass


def release_claim(claim) -> None:
    """Hand `claim`'s rows back to pending when their answer was not written; a no-op for None or a claim without release(); never raises."""
    try:
        getattr(claim, 'release', lambda: None)()
    except Exception:  # noqa: BLE001 -- releasing never breaks a hook
        pass


def held_drain(payload: dict, claims: 'list | None' = None) -> str:
    """Return held context when it is the complete hook response.

    Subagent payloads (`agent_id` present) never drain the parent EM's held peer mail.
    With `claims` a list, the claim is appended for the caller to settle_claim() after the answer is written; without it the rows settle at once, for a caller that has no later write point."""
    if isinstance(payload, dict) and payload.get("agent_id"):
        return ''
    text, receipt = held_response(payload)
    if receipt is not None and receipt(text) is False:
        release_claim(receipt)
        return ''
    if claims is not None:
        if receipt is not None:
            claims.append(receipt)
    else:
        settle_claim(receipt)
    return text


def with_held(output: dict, held: str, event: str = 'PostToolUse') -> dict:
    """`output` with `held` appended to its `event` additionalContext; `output` itself when `held` is empty."""
    if not held:
        return output
    nested = output.get('hookSpecificOutput') if isinstance(output.get('hookSpecificOutput'), dict) else {}
    prior = nested.get('additionalContext')
    return {**output, 'hookSpecificOutput': {**nested, 'hookEventName': event,
                                             'additionalContext': f'{prior}\n\n{held}' if prior else held}}


def settle_held(output: dict, held: str, receipt) -> dict:
    """Persist the final response correlation before returning additionalContext; a refused receipt releases the claim and drops `held`."""
    response = with_held(output, held)
    if receipt is not None and receipt(response['hookSpecificOutput']['additionalContext']) is False:
        release_claim(receipt)
        return output
    return response


def handle(root: Path, event: str, payload: dict, env: dict) -> 'tuple[dict, list]':
    """One warm-engine round trip for one lifecycle event: (hook output, notices). Raises on any miss."""
    if not isinstance(payload, dict):
        raise ValueError('hook payload must be an object')
    request = {'jsonrpc': '2.0', 'id': 1, 'method': OP,
               'params': {'event': event, 'payload': payload, 'env': env, 'caller_pid': os.getpid()},
               '_caller': {'cwd': os.getcwd(), 'pid': os.getpid()},
               '_dispatch_key': f'{os.getpid()}-1-{time.monotonic_ns()}'}
    response = _dial(root, request)
    if isinstance(response, Exception):
        raise response
    result = response.get('result')
    error = response.get('error')
    if isinstance(error, dict) and error.get('code') == ENGINE_TOKEN_SKEW:
        raise _remote_skew(error, str(request.get('_engine_token', '?')))
    if 'error' in response or not isinstance(result, dict) or not isinstance(result.get('output'), dict):
        raise RuntimeError(f'warm engine refused {OP}: {str(response.get("error", response))[:200]}')
    return result['output'], list(result.get('notices') or ())


_DEGRADED_ONCE: set[tuple[str, str]] = set()


def main(argv: 'list[str] | None' = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    held = ''
    receipt = None
    payload = None
    try:
        event = args[args.index('--event') + 1]
        root = _engine_root(args)
        if event not in EVENTS or not root.is_absolute():
            raise ValueError('absolute engine root and lifecycle event are required')
        payload = json.load(sys.stdin)
        if event == 'PostToolUse' and not (isinstance(payload, dict) and payload.get('agent_id')):
            held, receipt = held_response(payload)
        output, notices = handle(root, event, payload, dict(os.environ))
        output = settle_held(output, held, receipt)
        for notice in notices:
            sys.stderr.write(f'{notice}\n')
        line = json.dumps(output) + '\n'
    except BaseException as exc:  # noqa: BLE001 -- a hook must never break the session
        text = _degrade_text(exc)
        sys.stderr.write(f'external session context unavailable: degraded: {text}\n')
        sid = payload.get('session_id') if isinstance(payload, dict) and isinstance(payload.get('session_id'), str) else ''
        deg_key = (sid, text)
        if sid and deg_key in _DEGRADED_ONCE:
            base = {}
        else:
            if sid:
                _DEGRADED_ONCE.add(deg_key)
            base = {'systemMessage': f'{HOOK}: degraded: {text}'}
        line = json.dumps(settle_held(base, held, receipt)) + '\n'
    return write_answer(line, receipt)


def write_answer(line: str, claim) -> int:
    """Write the hook answer `line` to stdout and flush, then settle `claim`'s rows; a write that fails releases them. Returns 0 either way (a broken pipe is not a hook failure)."""
    try:
        sys.stdout.write(line)
        sys.stdout.flush()
    except BaseException:  # noqa: BLE001 -- the answer was not written, so the text is still unread
        release_claim(claim)
        return 0
    settle_claim(claim)
    return 0


if __name__ == '__main__':
    if any(_a in ("-h", "--help") for _a in sys.argv[1:]):
        print("usage: coordinator-external-session [-h]\nprint the external session context (hook-driven bridge; takes no arguments)")
        raise SystemExit(0)
    try:
        _rc = main()
        sys.stdout.flush()
        sys.stderr.flush()
    except BaseException:  # noqa: BLE001 -- a broken pipe must not turn a degrade into exit 1
        _rc = 0
    os._exit(_rc)
