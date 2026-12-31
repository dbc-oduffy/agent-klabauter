"""`ssh-keygen` for tests, in process: mint an ed25519 key without a passphrase, show its fingerprint, sign, verify.

Keys, signatures and exit codes are those of OpenSSH: `tests/test_ssh_keygen.py` gives each side the other's work.
What is not modelled returns None, and the real program answers. For throwaway keys only: the arithmetic is plain Python
and takes a time that depends on the key.
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import os
import re
import socket
import struct
import textwrap
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Union

_KIND = "ssh-ed25519"
_BEGIN, _END = "-----BEGIN SSH SIGNATURE-----", "-----END SSH SIGNATURE-----"
_KEY_BEGIN, _KEY_END = "-----BEGIN OPENSSH PRIVATE KEY-----", "-----END OPENSSH PRIVATE KEY-----"
# One key, no cipher, no key derivation.
_PLAIN_KEY = b"openssh-key-v1\0" + b"\0\0\0\4none" * 2 + b"\0\0\0\0" + b"\0\0\0\1"
_SIGNER = re.compile(r'(\S+)(?: namespaces="([^"]*)")? ssh-ed25519 ([A-Za-z0-9+/=]+)(?: .*)?')
_REFUSED = b"Could not verify signature.\n"

Answer = Union[tuple[int, bytes, bytes], None]


# --- ed25519 (RFC 8032) ----------------------------------------------------

_P = 2**255 - 19
_ORDER = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_ROOT = pow(2, (_P - 1) // 4, _P)
_Point = tuple[int, int, int, int]  # extended coordinates X, Y, Z, T
_ZERO: _Point = (0, 1, 1, 0)


def _add(p: _Point, q: _Point) -> _Point:
    a = (p[1] - p[0]) * (q[1] - q[0]) % _P
    b = (p[1] + p[0]) * (q[1] + q[0]) % _P
    c = 2 * p[3] * q[3] * _D % _P
    d = 2 * p[2] * q[2] % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return e * f % _P, g * h % _P, f * g % _P, e * h % _P


def _times(scalar: int, point: _Point) -> _Point:
    total = _ZERO
    while scalar:
        if scalar & 1:
            total = _add(total, point)
        point = _add(point, point)
        scalar >>= 1
    return total


def _pack(point: _Point) -> bytes:
    inverse = pow(point[2], _P - 2, _P)
    x, y = point[0] * inverse % _P, point[1] * inverse % _P
    return (y | (x & 1) << 255).to_bytes(32, "little")


def _unpack(data: bytes) -> _Point:
    number = int.from_bytes(data, "little")
    y, odd = number & (1 << 255) - 1, number >> 255
    if len(data) != 32 or y >= _P:
        raise ValueError("not a point")
    square = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(square, (_P + 3) // 8, _P)
    if (x * x - square) % _P:
        x = x * _ROOT % _P
    if (x * x - square) % _P or (x == 0 and odd):
        raise ValueError("not a point")
    x = _P - x if x & 1 != odd else x
    return x, y, 1, x * y % _P


_BASE = _unpack((4 * pow(5, _P - 2, _P) % _P).to_bytes(32, "little"))


def _hash(*parts: bytes) -> int:
    return int.from_bytes(hashlib.sha512(b"".join(parts)).digest(), "little")


def _expand(seed: bytes) -> tuple[int, bytes, bytes]:
    """`(secret scalar, prefix, public key)` of a 32-byte seed."""
    digest = hashlib.sha512(seed).digest()
    scalar = int.from_bytes(digest[:32], "little") & (1 << 254) - 8 | 1 << 254
    return scalar, digest[32:], _pack(_times(scalar, _BASE))


def _signature(seed: bytes, message: bytes) -> bytes:
    scalar, prefix, public = _expand(seed)
    nonce = _hash(prefix, message) % _ORDER
    point = _pack(_times(nonce, _BASE))
    return point + ((nonce + _hash(point, public, message) * scalar) % _ORDER).to_bytes(32, "little")


def _is_signed(public: bytes, message: bytes, signature: bytes) -> bool:
    try:
        key, point = _unpack(public), _unpack(signature[:32])
    except ValueError:
        return False
    number = int.from_bytes(signature[32:], "little")
    if len(signature) != 64 or number >= _ORDER:
        return False
    return _pack(_times(number, _BASE)) == _pack(_add(point, _times(_hash(signature[:32], public, message) % _ORDER, key)))


# --- the files and signatures of OpenSSH -----------------------------------


def _string(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data


def _strings(data: bytes, most: int = 99) -> list[bytes]:
    parts: list[bytes] = []
    while data and len(parts) < most:
        (size,) = struct.unpack(">I", data[:4])
        if len(data) < 4 + size:
            raise ValueError("cut short")
        parts.append(data[4 : 4 + size])
        data = data[4 + size :]
    return parts


def _public_blob(public: bytes) -> bytes:
    return _string(_KIND.encode()) + _string(public)


def _fingerprint(blob: bytes) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def _signed_part(namespace: str, message: bytes) -> bytes:
    digest = hashlib.sha512(message).digest()
    return b"SSHSIG" + _string(namespace.encode()) + _string(b"") + _string(b"sha512") + _string(digest)


def _armored(blob: bytes, begin: str, end: str) -> bytes:
    lines = [begin, *textwrap.wrap(base64.b64encode(blob).decode(), 70), end]
    return "".join(line + "\n" for line in lines).encode()


def _unarmored(text: str, begin: str, end: str) -> bytes | None:
    text = text.strip()
    if not text.startswith(begin) or not text.endswith(end):
        return None
    return base64.b64decode("".join(text[len(begin) : -len(end)].split()), validate=True)


def answer(argv: Sequence[str], *, cwd: str, env: Mapping[str, str], given: bytes | None) -> Answer:
    """`(exit code, stdout, stderr)` of `argv` with `given` on standard input, or None for the real program."""
    args = list(argv[1:])
    options: dict[str, str] = {}
    while args:
        flag = args.pop(0)
        if flag == "-q":
            options["-q"] = ""
        elif flag in ("-t", "-N", "-C", "-f", "-Y", "-n", "-I", "-s", "-lf") and args:
            options[flag] = args.pop(0)
        else:
            return None
    named = set(options)
    try:
        if named == {"-lf"}:
            return _show(Path(cwd, options["-lf"]))
        if {"-q", "-t", "-N", "-f"} <= named <= {"-q", "-t", "-N", "-f", "-C"} and (options["-t"], options["-N"]) == ("ed25519", ""):
            return _mint(Path(cwd, options["-f"]), options.get("-C"))
        if options.get("-Y") == "sign" and named == {"-Y", "-n", "-f"} and given is not None:
            return _sign(Path(cwd, options["-f"]), options["-n"], given)
        if options.get("-Y") == "verify" and named == {"-Y", "-n", "-f", "-I", "-s"} and given is not None:
            return _verify(Path(cwd, options["-f"]), options["-I"], options["-n"], Path(cwd, options["-s"]), given)
    except (OSError, ValueError, struct.error, UnicodeError):
        return None
    return None


def _mint(path: Path, comment: str | None) -> Answer:
    public = path.with_name(path.name + ".pub")
    if path.exists() or public.exists() or not path.parent.is_dir():
        return None
    seed = os.urandom(32)
    raw = _expand(seed)[2]
    comment = f"{getpass.getuser()}@{socket.gethostname()}" if comment is None else comment
    public_blob = _public_blob(raw)
    secret = os.urandom(4) * 2 + b"".join(map(_string, (_KIND.encode(), raw, seed + raw, comment.encode())))
    secret += bytes(range(1, 1 + -len(secret) % 8))
    blob = _PLAIN_KEY + _string(public_blob) + _string(secret)
    text = _armored(blob, _KEY_BEGIN, _KEY_END)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
        handle.write(text)
    body = base64.b64encode(public_blob).decode()
    public.write_bytes(f"{_KIND} {body} {comment}".rstrip().encode() + b"\n")
    return 0, b"", b""


def _show(path: Path) -> Answer:
    kind, body, *comment = path.read_text(encoding="utf-8").strip().split(" ", 2)
    if kind != _KIND:
        return None
    line = f"256 {_fingerprint(base64.b64decode(body))} {comment[0] if comment else 'no comment'} (ED25519)\n"
    return 0, line.encode(), b""


def _sign(path: Path, namespace: str, message: bytes) -> Answer:
    if os.name != "nt" and path.stat().st_mode & 0o077:
        return None
    stored = _unarmored(path.read_text(encoding="utf-8"), _KEY_BEGIN, _KEY_END)
    if stored is None or not stored.startswith(_PLAIN_KEY) or not namespace:
        return None
    public, secret = _strings(stored[len(_PLAIN_KEY) :])
    kind, _raw, pair = _strings(secret[8:], 3)
    if kind != _KIND.encode():
        return None
    signature = _string(_KIND.encode()) + _string(_signature(pair[:32], _signed_part(namespace, message)))
    blob = b"SSHSIG" + struct.pack(">I", 1) + _string(public) + _string(namespace.encode())
    blob += _string(b"") + _string(b"sha512") + _string(signature)
    return 0, _armored(blob, _BEGIN, _END), b"Signing data on standard input\n"


def _verify(allowed: Path, identity: str, namespace: str, signature: Path, message: bytes) -> Answer:
    blob = _unarmored(signature.read_text(encoding="utf-8"), _BEGIN, _END)
    if blob is None or blob[:10] != b"SSHSIG" + struct.pack(">I", 1):
        return None
    public, signed_for, _reserved, digest, inner = _strings(blob[10:])
    kind, raw = _strings(public)
    inner_kind, signed = _strings(inner)
    if (kind, inner_kind, digest) != (_KIND.encode(), _KIND.encode(), b"sha512"):
        return None
    if signed_for != namespace.encode():
        return 255, _REFUSED, b"Couldn't verify signature: namespace does not match\r\n"
    if not _is_signed(raw, _signed_part(namespace, message), signed):
        return 255, _REFUSED, b"Signature verification failed: incorrect signature\r\n"
    for line in allowed.read_text(encoding="utf-8").splitlines():
        match = _SIGNER.fullmatch(line)
        if match is None or set(match[1]) & set("*?,!"):
            return None
        if match[1] == identity and match[2] in (None, namespace) and base64.b64decode(match[3]) == public:
            good = f'Good "{namespace}" signature for {identity} with ED25519 key {_fingerprint(public)}\n'
            return 0, good.encode(), b""
    return 255, _REFUSED, b""
