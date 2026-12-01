"""Budget months side by side (D81), and this one against the last (D80).

Pure: takes dates and amounts, returns sums. The service fetches what was
spent, paid and earned; this buckets it into budget months and works out a
pace.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Hashable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from fiscus.domain import recurrence
from fiscus.money import round_div

Period = tuple[date, date]


def periods(day: date, start_day: int, count: int) -> list[Period]:
    """`count` budget months, the last the one holding `day`, oldest first."""
    out: list[Period] = []
    p = recurrence.month_period(day, start_day)
    for _ in range(count):
        out.append(p)
        p = recurrence.month_period(p[0] - timedelta(days=1), start_day)
    out.reverse()
    return out


def bucket[K: Hashable](
    months: Sequence[Period], entries: Iterable[tuple[date, K, int]]
) -> list[dict[K, int]]:
    """Each entry's amount added up by key in the budget month its date is in.
    An entry outside every month is left out. `months` are in date order."""
    starts = [s for s, _e in months]
    out: list[dict[K, int]] = [{} for _ in months]
    for day, key, cents in entries:
        i = bisect_right(starts, day) - 1
        if i < 0 or day > months[i][1]:
            continue
        out[i][key] = out[i].get(key, 0) + cents
    return out


def same_point(start: date, today: date, before: Period) -> date:
    """The day as far into the budget month `before` as `today` is into the
    one starting `start`, at most its last day."""
    return min(before[0] + (today - start), before[1])


def scaled(values: Sequence[int | None], top: int = 100) -> list[int | None]:
    """Each value out of `top` of the largest, for drawing bars: nothing
    below nought, and None stays None (no figures that month)."""
    most = max((v for v in values if v is not None), default=0)
    if most <= 0:
        return [None if v is None else 0 for v in values]
    return [None if v is None else round_div(max(0, v) * top, most) for v in values]


def year_at_pace(months: Sequence[int]) -> int | None:
    """What a year comes to at the average of `months`; None with none."""
    if not months:
        return None
    return round_div(sum(months) * 12, len(months))


@dataclass(frozen=True)
class Pace:
    """Day-to-day spending this budget month so far against the last one's to
    the same day (D80)."""

    day: int  # how far into the budget month today is: 1 on its first day
    now_cents: int
    then_cents: int  # the last budget month, to the same day
    then_total_cents: int  # the last budget month in all

    @property
    def diff_cents(self) -> int:
        return self.now_cents - self.then_cents

    @property
    def state(self) -> str:
        """'more', 'less' or 'same' spent than by this day last month."""
        if self.diff_cents > 0:
            return 'more'
        if self.diff_cents < 0:
            return 'less'
        return 'same'
