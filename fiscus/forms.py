"""Small helpers for reading HTML form values."""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation

from fiscus.money import MoneyError, parse_cents


class FormError(ValueError):
    pass


# Any real date, and far from date.min and date.max, which recurring dates,
# the calendar and the forecast step past.
EARLIEST = date(1900, 1, 1)
LATEST = date(2199, 12, 31)


def iso_date(value: str | None) -> date | None:
    """A YYYY-MM-DD date from EARLIEST to LATEST, else None: for dates in a
    URL, where a bad one means the default."""
    try:
        day = date.fromisoformat((value or '').strip())
    except ValueError:
        return None
    return day if EARLIEST <= day <= LATEST else None


def req_date(value: str, label: str) -> date:
    day = iso_date(value)
    if day is None:
        raise FormError(f'{label}: enter a date from {EARLIEST.year} to {LATEST.year}')
    return day


def opt_date(value: str | None, label: str) -> date | None:
    if value is None or not value.strip():
        return None
    return req_date(value, label)


def ends_after(start: date, end: date | None, label: str = 'The end date') -> date | None:
    """`end`, refused when it is before `start`."""
    if end is not None and end < start:
        raise FormError(f'{label} is before the start')
    return end


def int_or(value: object, default: int = 0) -> int:
    """A whole number from a form or query value, else `default`."""
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def money(value: str, label: str, *, allow_negative: bool = True) -> int:
    try:
        return parse_cents(value, allow_negative=allow_negative)
    except MoneyError as exc:
        raise FormError(f'{label}: {exc}') from exc


def choice(value: str, options: tuple[str, ...], label: str) -> str:
    if value not in options:
        raise FormError(f'{label}: choose one of the options')
    return value


def _capped(v: str, label: str, max_len: int) -> str:
    if len(v) > max_len:
        raise FormError(f'{label}: keep it to {max_len} characters or fewer')
    return v


def text(value: str, label: str, max_len: int = 120) -> str:
    """Required text, trimmed. Only spaces counts as empty; longer than
    `max_len` is refused, not cut short (STANDARDS.md section 10)."""
    v = value.strip()
    if not v:
        raise FormError(f'{label} is required')
    return _capped(v, label, max_len)


def note(value: str | None, label: str, max_len: int = 120) -> str:
    """Optional text, trimmed: empty is allowed, too long is refused."""
    return _capped((value or '').strip(), label, max_len)


# A record edited on a stale page (STANDARDS.md section 10, D95).
STALE = 'This changed on another device, reload to see it.'


def stale(sent: object, version: int) -> bool:
    """Whether a form loaded at version `sent` is behind the row. A form
    that sends no version (an older page) is not checked."""
    if not isinstance(sent, str) or not sent.strip():
        return False
    return int_or(sent, -1) != version


def percent(value: str, label: str) -> str:
    """A change by a percentage, such as 3.5 for a pay rise or -10 for a
    cut, as a decimal string."""
    try:
        p = Decimal(value.strip().rstrip('%').strip())
    except InvalidOperation as exc:
        raise FormError(f'{label}: enter a percentage such as 3.5') from exc
    if not p.is_finite() or not -100 <= p <= 100:
        raise FormError(f'{label}: enter a percentage between -100 and 100')
    return format(p.normalize(), 'f') if p else '0'


def rate(value: str, label: str) -> str:
    try:
        r = Decimal(value.strip().rstrip('%'))
    except InvalidOperation as exc:
        raise FormError(f'{label}: enter a rate such as 6.24') from exc
    if not r.is_finite() or not 0 <= r < 50:
        raise FormError(f'{label}: enter a yearly rate between 0 and 50')
    return str(r.normalize()) if r != 0 else '0'
