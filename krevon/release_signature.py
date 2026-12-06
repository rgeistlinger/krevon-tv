"""Check a signature made with Krevon's release key, without openssl
(2026-11-30).

Releases are signed with ``openssl dgst -sha256 -sign <key>`` (ECDSA on
the P-256 curve, docs/releasing.md "Signing"), and the public half ships
in install/release-signing-key.pem. The server's install script checks
with openssl; a Windows TV has no openssl, so the Windows updater checks
with this: the standard ECDSA verification, in plain Python (one check
per update, so speed does not matter). Nothing here signs.
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
from typing import Optional, Tuple

# The P-256 curve (NIST, also called prime256v1 / secp256r1).
_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_A = _P - 3
_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
      0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)

# id-ecPublicKey and prime256v1, as they appear in the key's DER.
_OID_EC = bytes.fromhex("06072a8648ce3d0201")
_OID_P256 = bytes.fromhex("06082a8648ce3d030107")

Point = Optional[Tuple[int, int]]


def _add(p1: Point, p2: Point) -> Point:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    (x1, y1), (x2, y2) = p1, p2
    if x1 == x2 and (y1 + y2) % _P == 0:
        return None
    if p1 == p2:
        m = (3 * x1 * x1 + _A) * pow(2 * y1, -1, _P) % _P
    else:
        m = (y2 - y1) * pow(x2 - x1, -1, _P) % _P
    x3 = (m * m - x1 - x2) % _P
    return x3, (m * (x1 - x3) - y1) % _P


def _mul(k: int, point: Point) -> Point:
    result: Point = None
    addend = point
    while k:
        if k & 1:
            result = _add(result, addend)
        addend = _add(addend, addend)
        k >>= 1
    return result


def _on_curve(point: Tuple[int, int]) -> bool:
    x, y = point
    return 0 <= x < _P and 0 <= y < _P and (y * y - (x * x * x + _A * x + _B)) % _P == 0


def public_key_from_pem(pem: str) -> Tuple[int, int]:
    """The point of a P-256 public key in PEM (SubjectPublicKeyInfo).
    Text before or after the block (the repository file has comments
    above it) is ignored. Raises ValueError for anything else."""
    m = re.search(r"-----BEGIN PUBLIC KEY-----(.+?)-----END PUBLIC KEY-----", pem, re.S)
    if not m:
        raise ValueError("no public key in the file")
    der = base64.b64decode("".join(m.group(1).split()))
    if _OID_EC not in der or _OID_P256 not in der or len(der) < 65 or der[-65] != 4:
        raise ValueError("not a P-256 public key")
    point = (int.from_bytes(der[-64:-32], "big"), int.from_bytes(der[-32:], "big"))
    if not _on_curve(point):
        raise ValueError("the key is not a point on P-256")
    return point


def _der_signature(sig: bytes) -> Tuple[int, int]:
    """(r, s) from the DER ECDSA-Sig-Value openssl writes."""
    def read_int(buf: bytes, at: int) -> Tuple[int, int]:
        if buf[at] != 0x02:
            raise ValueError("bad signature")
        length = buf[at + 1]
        if length > 33:
            raise ValueError("bad signature")
        return int.from_bytes(buf[at + 2:at + 2 + length], "big"), at + 2 + length
    if len(sig) < 8 or sig[0] != 0x30 or sig[1] != len(sig) - 2:
        raise ValueError("bad signature")
    r, at = read_int(sig, 2)
    s, at = read_int(sig, at)
    if at != len(sig):
        raise ValueError("bad signature")
    return r, s


def verify(data: bytes, signature: bytes, public_key: Tuple[int, int]) -> bool:
    """True when ``signature`` (DER, as openssl makes it) is the release
    key's signature of ``data`` (hashed with SHA-256). Never raises."""
    try:
        r, s = _der_signature(signature)
    except (ValueError, IndexError):
        return False
    if not (1 <= r < _N and 1 <= s < _N):
        return False
    e = int.from_bytes(hashlib.sha256(data).digest(), "big")
    w = pow(s, -1, _N)
    point = _add(_mul(e * w % _N, _G), _mul(r * w % _N, public_key))
    return point is not None and point[0] % _N == r


def default_public_key_path() -> str:
    """install/release-signing-key.pem next to the code (also in the
    packaged Windows player, which carries the file)."""
    import sys
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "install", "release-signing-key.pem")


def verify_with_release_key(data: bytes, signature_b64: str, pem_path: Optional[str] = None) -> bool:
    try:
        with open(pem_path or default_public_key_path(), encoding="utf-8") as f:
            key = public_key_from_pem(f.read())
        return verify(data, base64.b64decode(signature_b64), key)
    except (OSError, ValueError):
        return False
