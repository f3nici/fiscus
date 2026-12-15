"""Authenticator app codes (TOTP, RFC 6238) and recovery codes, from hmac.

Six digits, a 30 second step and SHA-1, which every authenticator app reads.
A code is accepted one step either side of now, and never at or before the
last step already used, so a code seen over a shoulder cannot be used again.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
from datetime import datetime
from urllib.parse import quote, urlencode

DIGITS = 6
STEP = 30
WINDOW = 1
RECOVERY_CODES = 10


def new_secret() -> str:
    """160 random bits in base32, as authenticator apps take them."""
    return base64.b32encode(secrets.token_bytes(20)).decode('ascii').rstrip('=')


def _key(secret: str) -> bytes:
    clean = secret.replace(' ', '').upper()
    return base64.b32decode(clean + '=' * (-len(clean) % 8))


def step_at(when: datetime) -> int:
    return int(when.timestamp()) // STEP


def code_at(secret: str, step: int) -> str:
    digest = hmac.new(_key(secret), struct.pack('>Q', step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack('>I', digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10**DIGITS).zfill(DIGITS)


def match(secret: str, code: str, when: datetime, last_step: int | None) -> int | None:
    """The step `code` is for, if it is right now and not used before; else None."""
    digits = ''.join(ch for ch in code if ch.isdigit())
    if len(digits) != DIGITS or len(digits) != len(code.strip().replace(' ', '')):
        return None
    now = step_at(when)
    found = None
    for step in range(now - WINDOW, now + WINDOW + 1):
        if hmac.compare_digest(code_at(secret, step), digits):
            found = step
    if found is None or (last_step is not None and found <= last_step):
        return None
    return found


def grouped(secret: str) -> str:
    """The secret in fours, for typing into an app by hand."""
    return ' '.join(secret[i : i + 4] for i in range(0, len(secret), 4))


def otpauth_uri(secret: str, account: str, issuer: str) -> str:
    label = quote(f'{issuer}:{account}')
    query = urlencode(
        {
            'secret': secret,
            'issuer': issuer,
            'algorithm': 'SHA1',
            'digits': DIGITS,
            'period': STEP,
        }
    )
    return f'otpauth://totp/{label}?{query}'


# ---------------------------------------------------------------- recovery


def new_recovery_codes() -> list[str]:
    """Ten codes of 80 random bits, like `a1b2-c3d4-e5f6-7a8b-9c0d`."""
    out = []
    for _ in range(RECOVERY_CODES):
        raw = secrets.token_hex(10)
        out.append('-'.join(raw[i : i + 4] for i in range(0, 20, 4)))
    return out


def _normalise(code: str) -> str:
    return ''.join(ch for ch in code.lower() if ch in '0123456789abcdef')


def hash_recovery(code: str) -> str:
    """A recovery code is 80 random bits, so a plain SHA-256 keeps it safe."""
    return hashlib.sha256(_normalise(code).encode()).hexdigest()


def use_recovery(code: str, hashes: list[str]) -> list[str] | None:
    """`hashes` without the one `code` matches, or None if it matches none."""
    if len(_normalise(code)) != 20:
        return None
    wanted = hash_recovery(code)
    left = [h for h in hashes if not hmac.compare_digest(h, wanted)]
    return left if len(left) < len(hashes) else None
