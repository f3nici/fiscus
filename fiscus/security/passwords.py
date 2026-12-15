"""Password hashing with scrypt, from the standard library.

STANDARDS.md asks for argon2id; Fiscus adds no dependency for it (D94), and
scrypt is memory-hard in the same way. A hash is stored as
`scrypt$<log2 n>$<r>$<p>$<salt>$<key>`, salt and key in base64, so its cost
can rise later and older hashes still verify (and are rehashed on sign-in).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

LOG_N = 15
R = 8
P = 1
KEY_BYTES = 32
# Enough for the cost above (128 * r * n bytes is 32 MiB) with room to spare.
MAX_MEM = 64 * 1024 * 1024

MIN_LENGTH = 10
MAX_LENGTH = 256


class PasswordError(ValueError):
    """A new password that cannot be used, with a message safe to show."""


def _derive(password: str, salt: bytes, log_n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode(), salt=salt, n=2**log_n, r=r, p=p, maxmem=MAX_MEM, dklen=KEY_BYTES
    )


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode('ascii')


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    key = _derive(password, salt, LOG_N, R, P)
    return f'scrypt${LOG_N}${R}${P}${_b64(salt)}${_b64(key)}'


def verify(password: str, stored: str | None) -> bool:
    """Whether `password` matches `stored`. With nothing stored it still does
    the work of a real check, so a missing password takes as long as a wrong one."""
    if not stored:
        _derive(password, b'\0' * 16, LOG_N, R, P)
        return False
    try:
        scheme, log_n, r, p, salt, key = stored.split('$')
        if scheme != 'scrypt':
            return False
        want = base64.b64decode(key)
        got = _derive(password, base64.b64decode(salt), int(log_n), int(r), int(p))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)


def needs_rehash(stored: str) -> bool:
    return not stored.startswith(f'scrypt${LOG_N}${R}${P}$')


def check_new(password: str, again: str) -> str:
    """A new password, or PasswordError in plain words."""
    if password != again:
        raise PasswordError('The two passwords are not the same.')
    if len(password) < MIN_LENGTH:
        raise PasswordError(f'Use at least {MIN_LENGTH} characters.')
    if len(password) > MAX_LENGTH:
        raise PasswordError(f'Use at most {MAX_LENGTH} characters.')
    if not password.strip():
        raise PasswordError('A password cannot be only spaces.')
    return password
